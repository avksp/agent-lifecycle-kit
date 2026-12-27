"""Bounded Claude Code stream-json usage normalizer."""

from __future__ import annotations

from typing import Any

from agent_lifecycle.host_protocol import NormalizedUsage, parse_bounded_jsonl_objects, safe_session_identifier
from agent_lifecycle.host_protocol.usage_normalizers import normalize_token_snapshot


def parse_usage(source: str | bytes, *, wall_seconds: float = 0.0, max_bytes: int = 8 * 1024 * 1024) -> NormalizedUsage:
    events = parse_bounded_jsonl_objects(source, max_bytes=max_bytes)
    usage: dict[str, Any] = {}
    session_id = None
    tool_calls = 0
    for event in events:
        session_id = session_id or safe_session_identifier(event.get("session_id")) or safe_session_identifier(event.get("sessionId"))
        candidate = event.get("usage")
        if isinstance(candidate, dict):
            usage = candidate
        if event.get("type") in {"tool_use", "tool_call"}:
            tool_calls += 1
    return normalize_token_snapshot(
        usage,
        {
            "input_tokens": ("input_tokens", "inputTokens"),
            "output_tokens": ("output_tokens", "outputTokens"),
            "cache_read": ("cache_read_input_tokens", "cacheReadInputTokens"),
            "cache_write": ("cache_creation_input_tokens", "cacheCreationInputTokens"),
        },
        tool_calls=tool_calls,
        wall_seconds=wall_seconds,
        session_id=session_id,
        event_count=len(events),
    )
