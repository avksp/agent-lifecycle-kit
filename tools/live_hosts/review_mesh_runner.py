"""Optional host integration for one ordinary Review Mesh assignment.

No default host, credentials, accounting store or CLI. Only the trusted project
owner may supply a start capability. Packet contents never select a transport.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from tools.live_hosts import opencode_review
from tools.live_hosts.review_mesh_hosts import TEMPLATES, ReviewCommand

from agent_lifecycle.adapter_sessions.external_jobs import ProcessRunner, run_external_job
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, load_json_object, prepare_json_object
from agent_lifecycle.contracts.process_execution_schemas import command_identity_hash
from agent_lifecycle.quality.cross_check import review_budget_warnings
from agent_lifecycle.review_mesh.assignments import reviewer_packet_from_assignment
from agent_lifecycle.review_mesh.contracts import require_review_mesh_assignment_pass, validate_review_mesh_assignment
from agent_lifecycle.review_mesh.preflight import reviewer_preflight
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


def _require_portable(value: dict[str, Any], route: Route, aliases: tuple[str, ...]) -> None:
    """Keep literal route identifiers out of portable JSON, including labels and findings."""
    if any(type(name) is not str or not name.strip() for name in aliases):
        raise LifecycleError("review-host-route-invalid", "Missing model alias")
    names = "|".join(re.escape(name.casefold()) for name in (route.host, route.model, *aliases))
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


class DispatchPin(NamedTuple):
    """Trusted host record retained separately from the external job."""

    key: Key
    operation_digest: str
    view_digest: str

    def require_history(self, key: Key, job: dict[str, Any], preparation: JournalPreparationAdmission) -> None:
        """Check original dispatch only. Current read access is enforced by the owner."""
        if (
            self.key != key
            or type(preparation) is not JournalPreparationAdmission
            or preparation.operation.binding_digest != self.operation_digest
            or preparation.operation.input_digest != job.get("requestDigest")
            or preparation.operation.retry_ordinal != 0
        ):
            raise LifecycleError("review-host-history-mismatch", "Original review operation required")
        preparation.require_recorded_dispatch()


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
        consume its bound invocation once at dispatch. Persist the raw
        response and usage evidence together before returning an observation.
        """
        ...

    def publish(self, key: Key, observation: Observation, result: bytes) -> None:
        """Conditionally persist one matching import or verify exact concurrent replay."""
        ...


def _approved(
    *, packet: bytes, profile: bytes, approved_digest: str, route: Route, aliases: tuple[str, ...] = ()
) -> tuple[Key, bytes, dict[str, Any], dict[str, Any]]:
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
    _require_portable(document, route, aliases)
    return key, wire, policy, document


def review_job_request(key: Key, route: Route, request: bytes) -> dict[str, Any]:
    """Same native attempt namespace and bounds for dispatch and recovery."""
    job = load_json_object(request, label="approved review job")
    limits = job.get("limits")
    limit = limits.get("maxOutputBytes") if isinstance(limits, dict) else None
    if (
        not isinstance(limits, dict)
        or type(limit) is not int
        or not 0 < limit <= MAX_JSON_INPUT_BYTES
        or canonical_bytes(job) != request
        or route.digest() != key.route
        or not re.fullmatch("[0-9a-f]{64}", key.assignment)
        or job.get("operation") != key.assignment
        or job.get("jobId") != key.assignment
        or job.get("adapterId") != route.host
        or job.get("executionKind") != "PROCESS"
        or job.get("attempt") != 1
        or limits.get("maxAttempts") != 1
    ):
        raise LifecycleError("review-host-job-invalid", "Expected one bound review attempt")
    return job


def run_review_job(
    *,
    key: Key,
    packet: bytes,
    profile: bytes,
    route: Route,
    request: bytes,
    source_pins: dict[str, str],
    argv: list[str] | ReviewCommand,
    repository_root: Path,
    job_root: Path,
    qualification: Callable[[], dict[str, Any]],
    preparation: JournalPreparationAdmission,
    isolated_runner: ProcessRunner,
) -> tuple[dict[str, Any], DispatchPin]:
    """Inside a claimed Start only. The trusted host owns command, sandbox,
    fresh qualification, and private capture. Never infer isolation from stdin.
    The journal pins the entire qualification and the approved job request.
    """
    actual, wire, policy, document = _approved(packet=packet, profile=profile, approved_digest=key.packet, route=route)
    job = review_job_request(key, route, request)
    if (
        actual != key
        or packet != wire
        or type(preparation) is not JournalPreparationAdmission
        or preparation.operation.input_digest != job.get("requestDigest")
        or preparation.operation.retry_ordinal != 0
        or not callable(isolated_runner)
    ):
        raise LifecycleError("review-host-job-invalid", "Missing a bound review dispatch")
    if route.host in TEMPLATES and type(argv) is ReviewCommand:
        args = argv.arguments(route)
    elif route.host not in TEMPLATES and type(argv) is list:
        args = list(argv)
    else:
        raise LifecycleError("review-host-command-invalid", "Expected the bound host command template")
    pins = dict(source_pins)
    root = repository_root.resolve()

    def preflight() -> dict[str, Any]:
        current = dict(qualification())
        if isinstance(argv, ReviewCommand):
            argv.check(route, current)
        if (
            current.get("routeDigest") != key.route
            or current.get("packetOnlyEnforced") is not True
            or current.get("profileDigest") != canonical_digest(policy)
            or canonical_digest(current) != preparation.operation.route_qualification.digest
        ):
            raise LifecycleError("REVIEW_PREFLIGHT_UNAVAILABLE", "Review qualification changed")
        return reviewer_preflight(
            request=job,
            repository_root=root,
            source_pins=pins,
            packet=document,
            rendered_input=wire,
            argv=args,
            qualification=current,
            preparation=preparation,
        )

    approved_command = command_identity_hash(args)

    def isolated(command: list[str], **options: Any) -> dict[str, Any]:
        # Never pass repository cwd or the external-job artifact directory to a reviewer.
        options.pop("cwd")
        options.pop("env")
        result = isolated_runner(command, **options)
        if route.host == "opencode" and not options["cancel_event"].is_set():
            return opencode_review.classify_failure(result, approved_command, key.assignment)
        return result

    view = run_external_job(
        job,
        args,
        cwd=root,
        job_root=job_root,
        env={},
        stdin_text=wire.decode(),
        preparation=preparation,
        review_preflight=preflight,
        process_runner=isolated,
    )
    if isinstance(argv, ReviewCommand) and view["jobStatus"]["state"] == "SUCCEEDED":
        receipt = view.get("processReceipt")
        if not isinstance(receipt, dict) or receipt.get("commandIdentityHash") != command_identity_hash(args):
            raise LifecycleError("review-host-command-mismatch", "Unexpected executed review command")
    return view, DispatchPin(key, preparation.operation.binding_digest, view["viewDigest"])


def _usage_report(
    key: Key, observation: Observation, cap: dict[str, Any], *, live: bool, replay: bool
) -> dict[str, Any]:
    """One private observation per attempt. A replay reads the same counters."""
    try:
        record = load_json_object(observation.usage)
    except LifecycleError:
        record = {}
    usage: dict[str, int | None] = {"invocations": int(live), "wallSeconds": None}
    for name in ("inputTokens", "outputTokens", "cachedInputTokens", "cacheWriteTokens", "reasoningTokens"):
        value = record.get(name)
        usage[name] = value if type(value) is int and value >= 0 else None
    conflicts = record.get("conflicts")
    return {
        "attemptId": f"{key.assignment}-attempt-1",
        "replayed": replay,
        "usage": usage,
        "conflicts": conflicts if isinstance(conflicts, list) else [],
        "warnings": review_budget_warnings(usage, cap),
    }


def run_assignment(
    owner: Owner,
    *,
    packet: bytes,
    profile: bytes,
    approved_digest: str,
    route: Route,
    usage_by_attempt: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Import one response. Caller supplies independent approval, not a packet self-claim."""
    return run_bound_assignment(
        lambda _key, _wire: owner,
        usage_by_attempt=usage_by_attempt,
        packet=packet,
        profile=profile,
        approved_digest=approved_digest,
        route=route,
    )


def run_bound_assignment(
    bind: Callable[[Key, bytes], Owner],
    *,
    aliases: tuple[str, ...] = (),
    usage_by_attempt: dict[str, dict[str, Any]] | None = None,
    packet: bytes,
    profile: bytes,
    approved_digest: str,
    route: Route,
) -> dict[str, Any]:
    """Bind custody only after approval, using the exact bytes to dispatch."""
    key, wire, policy, document = _approved(
        packet=packet, profile=profile, approved_digest=approved_digest, route=route, aliases=aliases
    )
    assignment = document["assignment"]
    owner = bind(key, wire)
    attempt = owner.acquire(key)
    if type(attempt) not in (Start, Saved) or attempt.key != key:
        raise LifecycleError("review-host-attempt-invalid", "Expected the bound host attempt")
    if isinstance(attempt, Start):
        observation = attempt.invoke(wire)
        previous = None
    else:
        observation = attempt.observation
        previous = attempt.result
    if type(observation.observed_route) is not str or observation.observed_route != key.route:
        raise LifecycleError("review-host-route-unconfirmed", "Observed route missing or different")
    if usage_by_attempt is not None:
        report = _usage_report(
            key, observation, assignment["budgetCap"], live=route.live, replay=isinstance(attempt, Saved)
        )
        usage_by_attempt[report["attemptId"]] = report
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
    _require_portable(result, route, aliases)
    if previous is None:
        owner.publish(key, observation, prepare_json_object(result))
    elif result is not existing[0]:
        raise LifecycleError("review-host-result-invalid", "Stored import belongs to another assignment")
    return result
