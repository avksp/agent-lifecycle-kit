"""Optional host integration for one ordinary Review Mesh assignment.

No default host, credentials, accounting store or CLI. Only the trusted project
owner may supply a start capability. Packet contents never select a transport.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, NamedTuple, Protocol

from agent_lifecycle.contracts import LifecycleError, canonical_bytes
from agent_lifecycle.contracts.canonical import load_json_object, prepare_json_object
from agent_lifecycle.review_mesh.assignments import reviewer_packet_from_assignment
from agent_lifecycle.review_mesh.contracts import require_review_mesh_assignment_pass, validate_review_mesh_assignment
from agent_lifecycle.review_mesh.results import import_review_mesh_result


class Key(NamedTuple):
    assignment: str
    packet: str


class Observation(NamedTuple):
    response: bytes
    usage: bytes


class Start(NamedTuple):
    key: Key
    invoke: Callable[[bytes], Observation]


class Saved(NamedTuple):
    key: Key
    response: bytes
    result: bytes | None


class Owner(Protocol):
    """Bound to one trusted scope. All methods require current access to this assignment."""

    def acquire(self, key: Key) -> Start | Saved:
        """Atomically recover or reserve once by assignment, rejecting packet drift.

        Only return Start after checking capabilities, authority, clock and funding
        and durably recording an uncertain attempt. Never reissue a lost start.
        The callback must check the approved packet, recheck admission and
        consume its bound invocation once at dispatch.
        """
        ...

    def save(self, key: Key, observation: Observation) -> None:
        """Persist private response and usage together once before any parsing."""
        ...

    def publish(self, key: Key, response: bytes, result: bytes) -> None:
        """Conditionally persist one matching import or verify exact concurrent replay."""
        ...


def run_assignment(owner: Owner, *, packet: bytes, profile: bytes, approved_digest: str) -> dict[str, Any]:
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
    key = Key(assignment["assignmentDigest"], approved_digest)
    attempt = owner.acquire(key)
    if type(attempt) not in (Start, Saved) or attempt.key != key:
        raise LifecycleError("review-host-attempt-invalid", "Expected the bound host attempt")
    if isinstance(attempt, Start):
        observation = attempt.invoke(wire)
        owner.save(key, observation)
        response = observation.response
        previous = None
    else:
        response = attempt.response
        previous = attempt.result
    existing = [] if previous is None else [load_json_object(previous, label="prior review result")]
    result = import_review_mesh_result(
        profile=policy,
        assignment=assignment,
        reviewer_output=load_json_object(response, label="private reviewer response"),
        existing_results=existing,
    )
    if previous is None:
        owner.publish(key, response, prepare_json_object(result))
    elif result is not existing[0]:
        raise LifecycleError("review-host-result-invalid", "Stored import belongs to another assignment")
    return result
