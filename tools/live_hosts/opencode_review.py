"""Prepare and read one tool-free OpenCode 2.7.0 review from private owner evidence."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_lifecycle.contracts import LifecycleError, load_json_object, sha256_hex
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES
from agent_lifecycle.contracts.process_execution_schemas import validate_process_execution_receipt
from agent_lifecycle.host_protocol.opencode_compatibility import model_arguments
from agent_lifecycle.host_protocol.usage_normalizers import parse_bounded_jsonl_objects, safe_session_identifier

if TYPE_CHECKING:
    from tools.live_hosts.review_policy import ProcedureFiles


def procedure_profile(procedure: ProcedureFiles) -> dict[str, Any]:
    """Private overlay for a fresh isolated host. Only accept the qualified procedure."""
    prompt = procedure.instructions().decode("utf-8")
    return {
        "agent": {"alk-reviewer": {"mode": "primary", "permission": {"*": "deny"}, "prompt": prompt}},
        "permission": {"*": "deny"},
    }


def _require(ok: bool) -> None:
    if not ok:
        raise LifecycleError("review-opencode-capture-invalid", "Expected one bound OpenCode review")


def _record(value: Any, fields: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() - set(fields.split()):
        raise LifecycleError("review-opencode-capture-invalid", "Unexpected review record")
    return value


def _error_kind(stdout: str) -> str:
    events = parse_bounded_jsonl_objects(stdout, strict=True, max_bytes=65536, max_events=2)
    _require(stdout.endswith("\n") and len(stdout.splitlines()) == len(events) and bool(events))
    terminal = _record(events[-1], "type timestamp sessionID error")
    session = safe_session_identifier(terminal.get("sessionID"))
    _require(session is not None and session.startswith("ses_") and terminal.get("type") == "error")
    _require(all(type(e.get("timestamp")) is int and e["timestamp"] >= 0 for e in events))
    if len(events) == 1:
        error = _record(terminal.get("error"), "type message")
        _require(error.get("type") == "provider.no-route" and isinstance(error.get("message"), str))
        return "ADAPTER_SETUP_FAILED"

    start = _record(events[0], "type timestamp sessionID part")
    part = _record(start.get("part"), "type id messageID sessionID")
    _require(start.get("type") == "step_start" and part.get("type") == "step-start")
    _require(start.get("sessionID") == part.get("sessionID") == session and start["timestamp"] <= terminal["timestamp"])
    _require(all(safe_session_identifier(part.get(key)) for key in ("id", "messageID")))
    error = _record(terminal.get("error"), "type message status response retryAfterMs")
    _require(isinstance(error.get("message"), str) and type(error.get("status")) is int)
    if error.get("type") == "provider.free-limit":
        delay = error.get("retryAfterMs")
        _require(error["status"] == 429 and type(delay) is int and delay >= 0)
    else:
        _require(error.get("type") == "provider.auth" and error["status"] in (401, 403) and "retryAfterMs" not in error)
    response = _record(error.get("response"), "body")
    _require(isinstance(response.get("body"), str))
    return "PROVIDER_REFUSED"


def classify_failure(process: dict, command: str, assignment: str) -> dict:
    """Only annotate a bound, complete OpenCode failure. Preserve all other diagnostics."""
    if "reviewFailure" in process or process.get("status") != "FAIL":
        return process
    try:
        receipt = process["processReceipt"]
        _require(isinstance(receipt, dict) and isinstance(receipt.get("resources"), dict))
        _require(validate_process_execution_receipt(receipt)["status"] == "PASS")
        _require(receipt["commandIdentityHash"] == command and receipt["adapterId"] == "opencode")
        _require(receipt["operationId"] == assignment and receipt["attemptId"] == assignment + "-attempt-1")
        _require(process["processStarted"] is True and process["outputLimitExceeded"] is False)
        _require(process["cleanup"] == receipt["cleanup"] and receipt["cleanup"]["status"] == "PASS")
        for item in (receipt, process):
            _require(item["timedOut"] is False and item["cancelled"] is False and item["status"] == "FAIL")
            _require(type(item["exitCode"]) is int and item["exitCode"] == 1)
            _require(item["blockers"] == [{"code": "adapter-process-nonzero-exit", "exitCode": 1}])
        _require(isinstance(process["stdout"], str) and isinstance(process["stderr"], str))
        _require(len(process["stdout"].encode()) + len(process["stderr"].encode()) == process["outputBytes"])
        failure = _error_kind(process["stdout"])
    except (LifecycleError, KeyError, TypeError, ValueError, RecursionError):
        return process
    return dict(process, reviewFailure=failure)


def _usage(*records: dict) -> dict:
    # This host reports uncached input separately. Never trust a partial total.
    samples: list[dict] = [r["tokens"] if isinstance(r.get("tokens"), dict) else {} for r in records]
    conflicts = []

    def count(name: str, cache: bool = False) -> int | None:
        values = []
        for sample in samples:
            source = sample.get("cache") if cache else sample
            value = source.get(name) if isinstance(source, dict) else None
            if value is not None:
                values.append(value)
        if any(type(v) is not int or v < 0 or v != values[0] for v in values):
            conflicts.append(name)
        elif len(values) == len(records):
            return values[0]
        return None

    prompt, read, write = count("input"), count("read", True), count("write", True)
    total = None if prompt is None or read is None or write is None else prompt + read + write
    return dict(
        inputTokens=total,
        cachedInputTokens=read,
        cacheWriteTokens=write,
        outputTokens=count("output"),
        reasoningTokens=count("reasoning"),
        conflicts=conflicts,
    )


def _stream(stdout: bytes, session: str, message: str, text: str) -> dict:
    try:
        events = parse_bounded_jsonl_objects(stdout, strict=True, max_events=3)
    except LifecycleError as error:
        # A successful export can omit a retry present in stdout. Never remove it to admit the answer.
        if error.code == "usage-event-limit-exceeded":
            prefix = b"\n".join(stdout.split(b"\n", 2)[:2])
            first = parse_bounded_jsonl_objects(prefix, strict=True, max_events=2)
            if (
                len(first) == 2
                and first[0].get("type") == "step_start"
                and first[1].get("type") == "retry"
                and first[0].get("sessionID") == first[1].get("sessionID") == session
                and isinstance(part := first[0].get("part"), dict)
                and part.get("type") == "step-start"
                and part.get("sessionID") == session
                and part.get("messageID") == first[1].get("messageID") == message
            ):
                raise LifecycleError(
                    error.code,
                    "OpenCode reported an internal retry. Preserve the capture and reconcile usage before another call.",
                    {"reasonCode": "OPENCODE_RETRY_OBSERVED"},
                ) from None
        raise
    _require(stdout.endswith(b"\n") and len(events) == 3)
    ids = set()
    for event, kind, extra in zip(
        events, ("step_start", "text", "step_finish"), ("", "text time", "reason cost tokens"), strict=True
    ):
        _record(event, "type timestamp sessionID part")
        part = _record(event.get("part"), "id sessionID messageID type " + extra)
        _require(event.get("type") == kind and part.get("type") == kind.replace("_", "-"))
        _require(event.get("sessionID") == part.get("sessionID") == session and part.get("messageID") == message)
        part_id = safe_session_identifier(part.get("id"))
        _require(part_id is not None and part_id not in ids)
        ids.add(part_id)
    _require(events[1]["part"].get("text") == text and events[2]["part"].get("reason") == "stop")
    return events[2]["part"]


def decode(
    export: bytes, stdout: bytes, packet: bytes, session_hash: str, selector: str, effort: str
) -> tuple[bytes, dict]:
    doc = _record(load_json_object(export), "info messages")
    info = _record(doc.get("info"), "id projectID agent model cost tokens outcome time title location")
    session = safe_session_identifier(info.get("id"))
    if session is None or sha256_hex(session.encode()) != session_hash:
        raise LifecycleError("review-opencode-capture-invalid", "Unbound session")
    _require(info.get("title") == "alk-review")
    messages = doc.get("messages", [])
    _require(isinstance(messages, list) and len(messages) == 3)
    user = _record(messages[0], "id time text files type")
    answer = _record(messages[1], "id time type agent model content finish rawFinish cost tokens")
    end = _record(messages[2], "id time type outcome")
    ids = {safe_session_identifier(m.get("id")) for m in messages}
    _require(len(ids) == 3 and None not in ids)
    _require([m.get("type") for m in messages] == ["user", "assistant", "idle"])
    _require(user.get("files") == [] and user.get("text") == packet.decode())
    _require(info.get("outcome") == end.get("outcome") == "succeeded")
    _require(answer.get("finish") == answer.get("rawFinish") == "stop")
    _require(info.get("agent") == answer.get("agent") == "alk-reviewer")
    _require(model_arguments(2, selector, effort)[-1] == selector)
    provider, model = selector.split("#")[0].split("/", 1)
    _require(info.get("model") == answer.get("model") == dict(id=model, providerID=provider, variant=effort))
    content = answer.get("content", [])
    _require(isinstance(content, list) and len(content) == 1)
    item = _record(content[0], "type text")
    text = item.get("text", "")
    _require(item.get("type") == "text" and isinstance(text, str) and bool(text.strip()))
    finish = _stream(stdout, session, answer["id"], text)
    try:
        return text.encode(), _usage(info, answer, finish)
    except UnicodeEncodeError:
        raise LifecycleError("review-opencode-capture-invalid", "Invalid review encoding") from None


# Supplied by the trusted owner. Only successful bounded local reads with
# attested cleanup, no provider access and the same private store are valid.
SessionReader = Callable[[list[str], Path], bytes]


def listed_session(read: SessionReader, binary: Path, scratch: Path, *, before: bool) -> str:
    raw = read([str(binary), "session", "list", "--standalone", "--format", "json", "--max-count", "2"], scratch)
    _require(type(raw) is bytes and 0 < len(raw) <= 65536)
    # Reuse the duplicate-key and nesting checks of the object loader.
    doc = load_json_object(b'{"sessions":' + raw + b"}")
    rows = doc.get("sessions", [])
    _require(set(doc) == {"sessions"} and isinstance(rows, list))
    if before:
        _require(not rows)
        return ""
    _require(len(rows) == 1)
    item = _record(rows[0], "id title updated created projectId directory")
    _require(item.get("directory") == str(scratch) and item.get("title") == "alk-review")
    session = safe_session_identifier(item.get("id"))
    if session is None or not re.fullmatch(r"ses_[A-Za-z0-9]+", session):
        raise LifecycleError("review-opencode-capture-invalid", "Expected one local session")
    return session


def read_export(read: SessionReader, binary: Path, scratch: Path) -> tuple[str, bytes]:
    session = listed_session(read, binary, scratch, before=False)
    raw = read([str(binary), "session", "export", "--standalone", session], scratch)
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_JSON_INPUT_BYTES)
    return sha256_hex(session.encode()), raw
