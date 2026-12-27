"""Bounded Qwen Code stream-json usage normalizer."""

from __future__ import annotations

from agent_lifecycle.host_protocol import NormalizedUsage
from agent_lifecycle.host_protocol.usage_normalizers import parse_stream_json_usage

RESULT_TYPES = {"result"}


def parse_usage(
    source: str | bytes, *, direct_receipt: bool = False, wall_seconds: float = 0.0, max_bytes: int = 8 * 1024 * 1024
) -> NormalizedUsage:
    return parse_stream_json_usage(
        source,
        result_types=RESULT_TYPES,
        direct_receipt=direct_receipt,
        usage_container_keys=("usage",),
        input_token_keys=("inputTokens", "input_tokens", "prompt_tokens", "promptTokens"),
        output_token_keys=("outputTokens", "output_tokens", "completion_tokens", "completionTokens"),
        total_token_keys=("billableTokens", "billable_tokens", "total_tokens", "totalTokens"),
        context_byte_keys=("cumulativeContextBytes", "cumulative_context_bytes", "contextBytes", "context_bytes"),
        wall_seconds=wall_seconds,
        max_bytes=max_bytes,
    )
