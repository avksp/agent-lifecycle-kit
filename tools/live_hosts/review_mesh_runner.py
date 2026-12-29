"""Optional host integration for one ordinary Review Mesh assignment.

No default host, credentials, accounting store or CLI. Only the trusted project
owner may supply a start capability. Packet contents never select a transport.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, NamedTuple, Protocol

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.canonical import load_json_object, prepare_json_object
from agent_lifecycle.review_mesh.assignments import reviewer_packet_from_assignment
from agent_lifecycle.review_mesh.contracts import require_review_mesh_assignment_pass, validate_review_mesh_assignment
from agent_lifecycle.review_mesh.results import import_review_mesh_result


class Route(NamedTuple):
    """Private canonical identities supplied by the host, never by the reviewer."""

    host: str
    model: str
    effort: str
    live: bool

    def identities(self) -> dict[str, str]:
        # A different host, effort or session must not imply a different model.
        return {
            "hostIdentityHash": canonical_digest({"host": self.host}),
            "modelIdentityHash": canonical_digest({"model": self.model}),
        }

    def digest(self) -> str:
        if type(self.live) is not bool or any(
            type(v) is not str or not v or v.strip() != v or len(v) > 256 for v in self[:3]
        ):
            raise LifecycleError("review-host-route-invalid", "Expected canonical route identifiers")
        return canonical_digest(self._asdict())


def _require_portable(value: dict[str, Any], route: Route) -> None:
    """Keep literal route identifiers out of portable JSON, including labels and findings."""
    names = "|".join(re.escape(name.casefold()) for name in (route.host, route.model))
    pattern = re.compile(rf"(?<![^\W_])(?:{names})(?![^\W_])")
    pending: list[Any] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str) and pattern.search(item.casefold()):
            raise LifecycleError("review-host-private-route", "Private route identity in portable content")


class Key(NamedTuple):
    assignment: str
    packet: str
    route: str


class Observation(NamedTuple):
    response: bytes
    usage: bytes
    observed_route: str | None  # Digest of actual execution, never copied from Key.


class Start(NamedTuple):
    key: Key
    invoke: Callable[[bytes], Observation]


class Saved(NamedTuple):
    key: Key
    observation: Observation
    result: bytes | None


class Owner(Protocol):
    """Bound to one trusted scope. All methods require current access to this assignment."""

    def acquire(self, key: Key) -> Start | Saved:
        """Atomically recover or reserve once by assignment, rejecting packet or route drift.

        Only return Start after checking the approved route, packet isolation,
        capabilities, authority, clock and funding
        and durably recording an uncertain attempt. Never reissue a lost start.
        The callback must check the approved packet, recheck admission and
        consume its bound invocation once at dispatch.
        """
        ...

    def save(self, key: Key, observation: Observation) -> None:
        """Persist private response and usage together once before any parsing."""
        ...

    def publish(self, key: Key, observation: Observation, result: bytes) -> None:
        """Conditionally persist one matching import or verify exact concurrent replay."""
        ...


def run_assignment(
    owner: Owner, *, packet: bytes, profile: bytes, approved_digest: str, route: Route
) -> dict[str, Any]:
    """Import one response. Caller supplies independent approval, not a packet self-claim."""
    document = load_json_object(packet, label="reviewer packet")
    policy = load_json_object(profile, label="review profile")
    assignment = document.get("assignment")
    if not isinstance(assignment, dict):
        raise LifecycleError("review-host-packet-invalid", "Missing host assignment")
    require_review_mesh_assignment_pass(validate_review_mesh_assignment(assignment, profile=policy))
    expected = reviewer_packet_from_assignment(assignment, profile=policy)
    wire = canonical_bytes(expected)
    if (
        type(approved_digest) is not str
        or expected["packetDigest"] != approved_digest
        or canonical_bytes(document) != wire
        or {"sessionDigest", "sessionId", "sessionUsage", "cumulativeUsageRequired"}.intersection(assignment["subject"])
    ):
        raise LifecycleError("review-host-packet-invalid", "Expected an approved ordinary per-call packet")
    if type(route) is not Route:
        raise LifecycleError("review-host-route-invalid", "Missing approved route")
    key = Key(assignment["assignmentDigest"], approved_digest, route.digest())
    if (route.live and policy["liveCallsAllowed"] is not True) or any(
        assignment["reviewer"].get(field) != value for field, value in route.identities().items()
    ):
        raise LifecycleError("review-host-route-invalid", "Approved route differs from assignment or policy")
    _require_portable(document, route)
    attempt = owner.acquire(key)
    if type(attempt) not in (Start, Saved) or attempt.key != key:
        raise LifecycleError("review-host-attempt-invalid", "Expected the bound host attempt")
    if isinstance(attempt, Start):
        observation = attempt.invoke(wire)
        owner.save(key, observation)
        previous = None
    else:
        observation = attempt.observation
        previous = attempt.result
    if type(observation.observed_route) is not str or observation.observed_route != key.route:
        raise LifecycleError("review-host-route-unconfirmed", "Observed route missing or different")
    output = load_json_object(observation.response, label="private reviewer response")
    if output.get("liveCallsStarted") is not route.live:
        raise LifecycleError("review-host-live-unconfirmed", "Response does not match observed live status")
    existing = [] if previous is None else [load_json_object(previous, label="prior review result")]
    result = import_review_mesh_result(
        profile=policy,
        assignment=assignment,
        reviewer_output=output,
        existing_results=existing,
    )
    _require_portable(result, route)
    if previous is None:
        owner.publish(key, observation, prepare_json_object(result))
    elif result is not existing[0]:
        raise LifecycleError("review-host-result-invalid", "Stored import belongs to another assignment")
    return result
