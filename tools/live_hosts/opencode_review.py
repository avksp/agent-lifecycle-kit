"""Read one tool-free OpenCode 2.7.0 review from private owner evidence."""

from typing import Any

from agent_lifecycle.contracts import LifecycleError, load_json_object, sha256_hex
from agent_lifecycle.host_protocol.opencode_compatibility import model_arguments
from agent_lifecycle.host_protocol.usage_normalizers import parse_bounded_jsonl_objects, safe_session_identifier


def _require(ok: bool) -> None:
    if not ok:
        raise LifecycleError("review-opencode-capture-invalid", "Expected one bound OpenCode review")


def _record(value: Any, fields: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() - set(fields.split()):
        raise LifecycleError("review-opencode-capture-invalid", "Unexpected review record")
    return value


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
    events = parse_bounded_jsonl_objects(stdout, strict=True, max_events=3)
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
