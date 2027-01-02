"""Capture or recover one tool-free Devin or OpenCode review under host admission.

The trusted host retains the original export and stdout privately before parsing.
It must pin a fresh session and successful process to the acquired key outside
the export, and reconstruct the observation from that capture on replay.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from tools.live_hosts import opencode_review
from tools.live_hosts.review_mesh_hosts import TEMPLATES, ReviewCommand
from tools.live_hosts.review_mesh_owner import Capture
from tools.live_hosts.review_mesh_runner import DispatchPin, Key, Observation, Route, review_job_request, run_review_job

from agent_lifecycle.adapter_sessions.external_jobs import (
    ProcessRunner,
    load_external_job_attempt,
    load_external_job_response,
)
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, load_json_object, sha256_hex
from agent_lifecycle.contracts.authority_io import hold_authority_directory, read_authority_bytes
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES
from agent_lifecycle.contracts.process_execution_schemas import (
    command_identity_hash,
    validate_process_execution_receipt,
)
from agent_lifecycle.host_protocol.usage_normalizers import safe_session_identifier


class Model(NamedTuple):
    """Owner-pinned catalog mapping, independent of the requested command line."""

    route: Route
    label: str
    uid: str


class Receipt(NamedTuple):
    """Private owner pins. Hash identifiers and exact byte streams with SHA-256."""

    key: Key
    model: Model
    session: str
    export: str
    stdout: str
    attempt_id: str
    command_hash: str
    process_hash: str
    process_receipt: str


def _require(condition: bool) -> None:
    if not condition:
        raise LifecycleError("review-host-capture-invalid", "Expected one bound review capture")


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LifecycleError("review-host-capture-invalid", "Missing host capture object")
    return value


def validate_session_source(
    route: Route, session_hash: str | None, read_session: opencode_review.SessionReader | None
) -> None:
    """Require exactly the session evidence shape supported by this host."""
    if read_session is not None:
        _require(session_hash is None and callable(read_session))
    else:
        _require(
            route.host == "devin"
            and type(session_hash) is str
            and re.fullmatch("[0-9a-f]{64}", session_hash) is not None
        )


def validate_fresh_session_store(evidence: dict[str, Any]) -> None:
    _require(evidence.get("freshSessionStore") is True)


def _completed_process(raw: bytes, pin: Receipt) -> None:
    """Require a successful, single native process, not just a well-formed receipt."""
    receipt = load_json_object(raw, label="private process receipt")
    try:
        validation = validate_process_execution_receipt(receipt)
    except (AttributeError, TypeError, ValueError):
        raise LifecycleError("review-host-capture-invalid", "Invalid process metadata") from None
    _require(validation["status"] == "PASS" and receipt["receiptDigest"] == pin.process_receipt)
    _require(type(pin.attempt_id) is str and bool(pin.attempt_id.strip()))
    for digest in (pin.command_hash, pin.process_hash):
        _require(type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest) is not None)
    expected = dict(
        adapterId=pin.model.route.host,
        operationId=pin.key.assignment,
        attemptId=pin.attempt_id,
        commandIdentityHash=pin.command_hash,
        processIdentityHash=pin.process_hash,
        status="PASS",
        exitCode=0,
        timedOut=False,
        cancelled=False,
        blockers=[],
        retry=dict(attempted=False, count=0, reason=None),
    )
    _require(canonical_bytes({k: receipt.get(k) for k in expected}) == canonical_bytes(expected))
    cleanup = receipt["cleanup"]
    _require(
        cleanup["status"] == "PASS"
        and cleanup.get("attestation") == "ATTESTED"
        and cleanup.get("directChildExited") is True
        and cleanup.get("knownDescendantsGone") is True
    )
    mode = cleanup.get("mode")
    _require(mode in ("posix-session", "windows-job"))
    _require(
        receipt.get("groupIdentityHash") == canonical_digest(dict(mode=mode, processIdentityHash=pin.process_hash))
    )
    if mode == "windows-job":
        _require(type(cleanup.get("activeProcessCount")) is int and cleanup["activeProcessCount"] == 0)


def _packet(key: Key, raw: bytes) -> None:
    packet = load_json_object(raw, label="review packet")
    assignment = _object(packet.get("assignment"))
    _require(canonical_bytes(packet) == raw)
    for obj, field, pin in ((packet, "packetDigest", key.packet), (assignment, "assignmentDigest", key.assignment)):
        _require(obj.get(field) == pin == canonical_digest({k: v for k, v in obj.items() if k != field}))


def _terminal(doc: dict, packet: bytes, model: Model) -> dict:
    agent = _object(doc.get("agent"))
    _require(doc.get("schema_version") == "ATIF-v1.7" and agent.get("version") == "3000.18.13")
    _require(agent.get("name") == "devin" and model.route.host == "devin" and model.route.live is True)
    _require(all(type(v) is str and bool(v.strip()) for v in (model.label, model.uid)))
    _require(agent.get("model_name") == model.label)
    steps = doc.get("steps")
    if not isinstance(steps, list) or len(steps) < 2:
        raise LifecycleError("review-host-capture-invalid", "Incomplete review steps")
    user = False
    for index, value in enumerate(steps, 1):
        step = _object(value)
        _require(type(step.get("step_id")) is int and step["step_id"] == index)
        if index == len(steps):
            break
        _require(step.get("tool_calls", []) == [])
        if step.get("source") == "user":
            _require(not user and step.get("message") == packet.decode("utf-8"))
            user = True
        else:
            _require(step.get("source") == "system")
    last = steps[-1]
    _require(user and last.get("source") == "agent" and last.get("tool_calls") == [])
    _require(last.get("model_name") == model.uid == _object(last.get("extra")).get("generation_model"))
    return last


def _usage(doc: dict, last: dict, pin: Receipt) -> bytes:
    # Keep cached input separate. Never add it a second time to prompt tokens.
    final = doc.get("final_metrics")
    step = last.get("metrics")
    totals = final if isinstance(final, dict) else {}
    metrics = step if isinstance(step, dict) else {}
    counts: dict[str, Any] = {
        "processReceiptDigest": pin.process_receipt,
        "sessionDigest": pin.session,
        "exportDigest": pin.export,
        "stdoutDigest": pin.stdout,
    }
    conflicts = []
    for field, name in (
        ("prompt_tokens", "inputTokens"),
        ("completion_tokens", "outputTokens"),
        ("cached_tokens", "cachedInputTokens"),
    ):
        a, b = metrics.get(field), totals.get("total_" + field)
        counts[name] = None
        if type(a) is int and type(b) is int and a == b and a >= 0:
            counts[name] = a
        elif a is not None and b is not None:
            conflicts.append(name)
    if (
        counts["inputTokens"] is not None
        and counts["cachedInputTokens"] is not None
        and counts["cachedInputTokens"] > counts["inputTokens"]
    ):
        counts["cachedInputTokens"] = None
        conflicts.append("cachedInputTokens")
    return canonical_bytes({**counts, "conflicts": conflicts})


def observe(
    *, key: Key, model: Model, packet: bytes, receipt: Receipt, process: bytes, export: bytes, stdout: bytes
) -> Observation:
    """Compare owner evidence only. The runner still checks policy and imports the answer."""
    _require(receipt.key == key)
    _require(
        all(type(raw) is bytes and 0 < len(raw) <= MAX_JSON_INPUT_BYTES for raw in (packet, process, export, stdout))
    )
    _require(sha256_hex(export) == receipt.export and sha256_hex(stdout) == receipt.stdout)
    _require(receipt.model == model and model.route.digest() == key.route)
    _require(model.route.host in TEMPLATES and model.route.live is True)
    _completed_process(process, receipt)
    _packet(key, packet)
    if model.route.host == "opencode":
        response, counts = opencode_review.decode(
            export, stdout, packet, receipt.session, model.uid, model.route.effort
        )
        usage = canonical_bytes(
            dict(
                counts,
                processReceiptDigest=receipt.process_receipt,
                sessionDigest=receipt.session,
                exportDigest=receipt.export,
                stdoutDigest=receipt.stdout,
            )
        )
        return Observation(response, usage, model.route.digest())
    doc = load_json_object(export, label="private Devin export")
    session = safe_session_identifier(doc.get("session_id"))
    if session is None or sha256_hex(session.encode()) != receipt.session:
        raise LifecycleError("review-host-capture-invalid", "Missing or inconsistent Devin session")
    last = _terminal(doc, packet, model)
    final = doc.get("final_metrics")
    if isinstance(final, dict) and final.get("total_steps") is not None:
        _require(type(final["total_steps"]) is int and final["total_steps"] == len(doc["steps"]))
    message = last.get("message")
    _require(isinstance(message, str) and bool(message.strip()) and stdout.endswith(b"\n"))
    try:
        _require(message == stdout[:-1].decode("utf-8"))
    except UnicodeDecodeError:
        raise LifecycleError("review-host-capture-invalid", "Invalid review encoding") from None
    return Observation(stdout[:-1], _usage(doc, last, receipt), model.route.digest())


def recover_job(
    *,
    key: Key,
    model: Model,
    packet: bytes,
    receipt: Receipt,
    export: bytes,
    job_root: Path,
    request: bytes,
    dispatch: DispatchPin,
    preparation: JournalPreparationAdmission,
    command: ReviewCommand | None = None,
) -> Observation:
    """Read a single native attempt. The host retains the approved request and
    original dispatch pin outside the job directory. Any failure
    leaves the assignment occupied. Transport PASS grants no review verdict.
    """
    _require(receipt.key == key and receipt.attempt_id == f"{key.assignment}-attempt-1")
    _require(model.route.host in TEMPLATES)
    if command is not None or model.route.host == "opencode":
        # Owner-supplied original command, independent of the session export.
        if type(command) is not ReviewCommand or command.selector != model.uid:
            raise LifecycleError("review-host-capture-invalid", "Missing original command pin")
        _require(command_identity_hash(command.arguments(model.route)) == receipt.command_hash)
    job = review_job_request(key, model.route, request)
    _require(type(dispatch) is DispatchPin)
    dispatch.require_history(key, job, preparation)
    view = load_external_job_attempt(job, job_root=job_root)
    _require(view["status"] == "PASS" and view["viewDigest"] == dispatch.view_digest)
    _require(canonical_bytes(view["request"]) == request)
    result = _object(view["result"])
    _require(result.get("verdict") == "PASS")
    response = load_external_job_response(job, job_root=job_root)
    _require(canonical_digest(response) == result.get("outputDigest"))
    return observe(
        key=key,
        model=model,
        packet=packet,
        receipt=receipt,
        export=export,
        process=canonical_bytes(_object(view["processReceipt"])),
        stdout=response["stdout"].encode(),
    )


@contextmanager
def _empty_scratch(scratch: Path) -> Iterator[None]:
    """The trusted host supplies a fresh private workspace in its sandbox."""
    _require(scratch.is_absolute())
    with hold_authority_directory(scratch) as directory:
        if directory.fd is not None:
            info = os.fstat(directory.fd)
            _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        else:
            from agent_lifecycle.contracts.windows_security import private_handle_fingerprint

            if directory.handle is None:
                raise LifecycleError("review-host-capture-invalid", "Private workspace unavailable")
            private_handle_fingerprint(directory.handle)
        with os.scandir(directory.fd if directory.fd is not None else scratch) as entries:
            _require(next(entries, None) is None)
        yield


def devin_session(read: opencode_review.SessionReader, binary: Path, scratch: Path, *, before: bool) -> str:
    raw = read([str(binary), "list", "--format", "json", "--process-model", "in-process"], scratch)
    _require(type(raw) is bytes and 0 < len(raw) <= 65536)
    doc = load_json_object(b'{"sessions":' + raw + b"}")
    rows = doc.get("sessions", [])
    _require(set(doc) == {"sessions"} and isinstance(rows, list))
    if before:
        _require(not rows)
        return ""
    _require(len(rows) == 1)
    row = _object(rows[0])
    expected_keys = {
        "id",
        "short_id",
        "working_directory",
        "working_directory_display",
        "last_activity_at",
        "last_activity_ago",
        "title",
        "state",
    }
    _require(set(row) == expected_keys)
    _require(row["state"] is None)
    _require(row["working_directory"] == str(scratch))
    session = safe_session_identifier(row["id"])
    if session is None or row["short_id"] != session:
        raise LifecycleError("review-host-capture-invalid", "Expected one local Devin session")
    return session


def capture_job(
    *,
    key: Key,
    packet: bytes,
    profile: bytes,
    route: Route,
    request: bytes,
    source_pins: dict[str, str],
    argv: ReviewCommand,
    repository_root: Path,
    job_root: Path,
    qualification: Callable[[], dict[str, Any]],
    preparation: JournalPreparationAdmission,
    isolated_runner: ProcessRunner,
    model: Model,
    scratch: Path,
    session_hash: str | None = None,
    read_session: opencode_review.SessionReader | None = None,
) -> Capture:
    """FileOwner dispatch callback. Only the host can attest a fresh session
    independently of the export and enforce the isolated process boundary.
    """
    _require(
        route == model.route and route.host in TEMPLATES and type(argv) is ReviewCommand and argv.selector == model.uid
    )
    validate_session_source(route, session_hash, read_session)
    _require(callable(isolated_runner) and type(model.label) is str and bool(model.label.strip()))
    command = argv.arguments(route)
    cmd_hash = command_identity_hash(command)
    wire_hash = sha256_hex(packet)
    attempt = f"{key.assignment}-attempt-1"
    identity = dict(operationId=key.assignment, attemptId=attempt, adapterId=route.host)
    starts: list[str] = []
    delivered: list[str] = []
    stdout: list[str] = []

    def started(event: dict[str, Any]) -> None:
        expected = dict(
            identity,
            argv=command,
            commandIdentityHash=cmd_hash,
            cwd=str(scratch),
            plannedStdinBytes=len(packet),
            plannedStdinSha256=wire_hash,
        )
        _require(not starts and all(event.get(k) == v for k, v in expected.items()))
        starts.append(event["processIdentityHash"])

    def accepted(event: dict[str, Any]) -> None:
        _require(len(starts) == 1 and not delivered)
        expected = dict(
            identity,
            processIdentityHash=starts[0],
            status="COMPLETE",
            expectedBytes=len(packet),
            acceptedBytes=len(packet),
            acceptedSha256=wire_hash,
            closeSucceeded=True,
            errorType=None,
        )
        _require(canonical_bytes({k: event[k] for k in expected}) == canonical_bytes(expected))
        delivered.append(event["processIdentityHash"])

    # The external job checks admission twice. Read the local store only
    # after initial approval and before the final grant and source checks.
    initial = True
    checked_empty = False

    def qualified() -> dict[str, Any]:
        nonlocal initial, checked_empty
        if read_session is not None and not initial:
            _require(not checked_empty)
            listing = devin_session if route.host == "devin" else opencode_review.listed_session
            listing(read_session, argv.binary, scratch, before=True)
            checked_empty = True
        initial = False
        evidence = dict(qualification())
        if read_session is not None:
            validate_fresh_session_store(evidence)
        return evidence

    def invoke(actual: list[str], **options: Any) -> dict[str, Any]:
        _require(actual == command and not starts)
        _require(read_session is None or checked_empty)
        result = isolated_runner(
            actual, **options, cwd=scratch, strict_utf8=True, on_started=started, on_input=accepted
        )
        stdout.append(sha256_hex(result["stdout"].encode()))
        return result

    with _empty_scratch(scratch):
        view, dispatch = run_review_job(
            key=key,
            packet=packet,
            profile=profile,
            route=route,
            request=request,
            source_pins=source_pins,
            argv=argv,
            repository_root=repository_root,
            job_root=job_root,
            qualification=qualified,
            preparation=preparation,
            isolated_runner=invoke,
        )
        _require(
            view["jobStatus"]["state"] == "SUCCEEDED"
            and view["result"]["verdict"] == "PASS"
            and view["result"]["complete"] is True
        )
        _require(len(starts) == len(stdout) == 1 and starts == delivered)
        process = _object(view["processReceipt"])
        pin = Receipt(
            key, model, session_hash or "", "", stdout[0], attempt, cmd_hash, starts[0], process["receiptDigest"]
        )
        _completed_process(canonical_bytes(process), pin)
        if read_session is not None and route.host == "opencode":
            digest, export = opencode_review.read_export(read_session, argv.binary, scratch)
            pin = pin._replace(session=digest)
        else:
            export = read_authority_bytes(scratch / "review.atif.json", root=scratch, max_bytes=MAX_JSON_INPUT_BYTES)
            if read_session is not None:
                # Keep the export even if the independent observation failed.
                # An empty pin is never eligible for import or retry.
                try:
                    session = devin_session(read_session, argv.binary, scratch, before=False)
                except Exception:  # noqa: BLE001 - preserve the rejected capture on any host callback failure
                    session = None
                if session is not None:
                    pin = pin._replace(session=sha256_hex(session.encode()))
    return _pack(pin, dispatch, request, export)


def _pack(pin: Receipt, dispatch: DispatchPin, request: bytes, export: bytes) -> Capture:
    _require(pin.key == dispatch.key)
    metadata = dict(
        pin._asdict(),
        export=sha256_hex(export),
        key=pin.key._asdict(),
        model=canonical_digest(pin.model),
        operation_digest=dispatch.operation_digest,
        view_digest=dispatch.view_digest,
        request=sha256_hex(request),
    )
    return Capture(canonical_bytes(metadata), export)


def restore_capture(
    raw: Capture,
    *,
    key: Key,
    model: Model,
    packet: bytes,
    job_root: Path,
    request: bytes,
    preparation: JournalPreparationAdmission,
    command: ReviewCommand | None = None,
) -> Observation:
    """FileOwner restore callback. No scratch, executable or live grant required."""
    fields = load_json_object(raw.pins, label="private host binding")
    _require(canonical_bytes(fields) == raw.pins)
    _require(
        fields.pop("key", None) == key._asdict()
        and fields.pop("model", None) == canonical_digest(model)
        and fields.pop("request", None) == sha256_hex(request)
    )
    try:
        dispatch = DispatchPin(key, fields.pop("operation_digest"), fields.pop("view_digest"))
        receipt = Receipt(key, model, **fields)
    except (KeyError, TypeError):
        raise LifecycleError("review-host-capture-invalid", "Incomplete private binding") from None
    return recover_job(
        key=key,
        model=model,
        packet=packet,
        receipt=receipt,
        export=raw.export,
        job_root=job_root,
        request=request,
        dispatch=dispatch,
        preparation=preparation,
        command=command,
    )
