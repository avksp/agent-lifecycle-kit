"""Read one already captured, tool-free Devin review. No launch or admission.

The trusted host retains the original export and stdout privately before parsing.
It must pin a fresh session and successful process to the acquired key outside
the export, and reconstruct the observation from that capture on replay.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, NamedTuple

from tools.live_hosts.review_mesh_runner import Key, Observation, Route

from agent_lifecycle.adapter_sessions.external_jobs import load_external_job_attempt, load_external_job_response
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, load_json_object, sha256_hex
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES
from agent_lifecycle.contracts.process_execution_schemas import validate_process_execution_receipt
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
        raise LifecycleError("review-devin-capture-invalid", "Expected one bound Devin review capture")


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LifecycleError("review-devin-capture-invalid", "Missing Devin capture object")
    return value


def _completed_process(raw: bytes, pin: Receipt) -> None:
    """Require a successful, single native process, not just a well-formed receipt."""
    receipt = load_json_object(raw, label="private process receipt")
    try:
        validation = validate_process_execution_receipt(receipt)
    except (AttributeError, TypeError, ValueError):
        raise LifecycleError("review-devin-capture-invalid", "Invalid process metadata") from None
    _require(validation["status"] == "PASS" and receipt["receiptDigest"] == pin.process_receipt)
    _require(type(pin.attempt_id) is str and bool(pin.attempt_id.strip()))
    for digest in (pin.command_hash, pin.process_hash):
        _require(type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest) is not None)
    expected = dict(
        adapterId="devin",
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
        raise LifecycleError("review-devin-capture-invalid", "Incomplete review steps")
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
    _completed_process(process, receipt)
    _packet(key, packet)
    doc = load_json_object(export, label="private Devin export")
    session = safe_session_identifier(doc.get("session_id"))
    _require(session is not None and sha256_hex(session.encode()) == receipt.session)
    last = _terminal(doc, packet, model)
    final = doc.get("final_metrics")
    if isinstance(final, dict) and final.get("total_steps") is not None:
        _require(type(final["total_steps"]) is int and final["total_steps"] == len(doc["steps"]))
    message = last.get("message")
    _require(isinstance(message, str) and bool(message.strip()) and stdout.endswith(b"\n"))
    try:
        _require(message == stdout[:-1].decode("utf-8"))
    except UnicodeDecodeError:
        raise LifecycleError("review-devin-capture-invalid", "Invalid review encoding") from None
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
    view_digest: str,
) -> Observation:
    """Read a single native attempt. The host retains the approved request and
    original run_external_job viewDigest outside the job directory. Any failure
    leaves the assignment occupied. Transport PASS grants no review verdict.
    """
    _require(receipt.key == key and receipt.attempt_id == f"{key.assignment}-attempt-1")
    _require(re.fullmatch("[0-9a-f]{64}", key.assignment) is not None)
    job = load_json_object(request, label="approved review job")
    _require(canonical_bytes(job) == request)
    _require(job.get("operation") == job.get("jobId") == key.assignment)
    _require(job.get("adapterId") == "devin" and job.get("executionKind") == "PROCESS")
    limits = _object(job.get("limits"))
    _require(job.get("attempt") == limits.get("maxAttempts") == 1)
    limit = limits.get("maxOutputBytes")
    _require(type(limit) is int and 0 < limit <= MAX_JSON_INPUT_BYTES)
    view = load_external_job_attempt(job, job_root=job_root)
    _require(view["status"] == "PASS" and view["viewDigest"] == view_digest)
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
