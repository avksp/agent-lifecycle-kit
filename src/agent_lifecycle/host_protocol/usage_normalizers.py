"""Provider-neutral usage normalization contracts and conservative fallback."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest, load_json_object, sha256_hex

USAGE_NORMALIZER_CONTRACT = "adapter-local-usage-normalizer.v1"
USAGE_NORMALIZER_STATUSES = {"UNSUPPORTED", "FIXTURE_ONLY", "QUALIFIED"}
USAGE_ARTIFACT_FORMATS = {"stream-jsonl"}
MAX_USAGE_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_USAGE_ARTIFACT_EVENTS = 10_000
MAX_USAGE_EVENT_BYTES = 256 * 1024
MAX_USAGE_EVENT_DEPTH = 16
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass(frozen=True, slots=True)
class NormalizedUsage:
    """Allowlisted counters extracted by a host-local parser."""

    input_tokens: int = 0
    output_tokens: int = 0
    billable_tokens: int = 0
    cumulative_context_bytes: int | None = None
    tool_calls: int = 0
    wall_seconds: float = 0.0
    cost_usd: float | None = None
    session_id: str | None = None
    event_count: int = 0
    cumulative_context_bytes_source: str | None = None
    counter_availability: frozenset[str] | None = None
    direct_receipt: bool = False

    @property
    def has_usage_attestation(self) -> bool:
        return bool(self.billable_tokens or self.input_tokens or self.output_tokens or self.cost_usd is not None)

    @property
    def has_calibration_attestation(self) -> bool:
        if self.direct_receipt or (self.counter_availability is not None and self.cumulative_context_bytes == 0):
            return False
        return self.has_usage_attestation and self.cumulative_context_bytes is not None

    def to_receipt_usage(self) -> dict[str, Any]:
        usage: dict[str, Any] = {}
        if self._counter_available("input_tokens"):
            usage["inputTokens"] = self.input_tokens
        if self._counter_available("output_tokens"):
            usage["outputTokens"] = self.output_tokens
        if self._counter_available("billable_tokens"):
            usage["billableTokens"] = self._billable_tokens()
        if self.counter_availability is not None and self.cumulative_context_bytes is not None:
            usage["cumulativeContextBytes"] = self.cumulative_context_bytes
        usage["toolCalls"] = self.tool_calls
        usage["wallSeconds"] = self.wall_seconds
        if self.cost_usd is not None:
            usage["costUsd"] = self.cost_usd
        if self.session_id:
            usage["sessionId"] = self.session_id
        return usage

    def to_model_usage(self) -> dict[str, int]:
        usage: dict[str, int] = {}
        if self._counter_available("input_tokens"):
            usage["inputTokens"] = _non_negative_int(self.input_tokens)
        if self._counter_available("output_tokens"):
            usage["outputTokens"] = _non_negative_int(self.output_tokens)
        if self._counter_available("billable_tokens"):
            usage["billableTokens"] = _non_negative_int(self._billable_tokens())
        if self.counter_availability is None or self.cumulative_context_bytes is not None:
            usage["cumulativeContextBytes"] = _non_negative_int(self.cumulative_context_bytes)
        usage["toolCalls"] = _non_negative_int(self.tool_calls)
        usage["wallSeconds"] = max(0, math.ceil(self.wall_seconds))
        return usage

    def to_calibration_usage(self) -> dict[str, Any]:
        usage: dict[str, Any] = self.to_model_usage()
        if self.counter_availability is not None and {"inputTokens", "outputTokens"} <= usage.keys():
            usage["billableTokens"] = max(self.billable_tokens, self.input_tokens + self.output_tokens)
        if self.cumulative_context_bytes_source:
            usage["cumulativeContextBytesSource"] = self.cumulative_context_bytes_source
        if self.session_id:
            usage["sessionId"] = self.session_id
        return usage

    def missing_counter_warnings(self) -> list[dict[str, Any]]:
        if self.counter_availability is None:
            return []
        missing: list[str] = []
        for field_name, receipt_name in (
            ("input_tokens", "inputTokens"),
            ("output_tokens", "outputTokens"),
            ("billable_tokens", "billableTokens"),
        ):
            if field_name not in self.counter_availability:
                missing.append(receipt_name)
        if self.cumulative_context_bytes is None:
            missing.append("cumulativeContextBytes")
        if not missing:
            return []
        token_missing = [name for name in missing if name != "cumulativeContextBytes"]
        code = "provider-usage-counters-unavailable" if len(token_missing) == 3 else "provider-usage-counters-partial"
        return [{"code": code, "severity": "warning", "missingCounters": missing}]

    def with_context_byte_proxy(self, value: int) -> NormalizedUsage:
        return replace(
            self,
            cumulative_context_bytes=_non_negative_int(value),
            cumulative_context_bytes_source="harness-observed-prompt-and-jsonl-bytes",
        )

    def _counter_available(self, field_name: str) -> bool:
        return self.counter_availability is None or field_name in self.counter_availability

    def _billable_tokens(self) -> int:
        if self.counter_availability is None:
            return max(self.billable_tokens, self.input_tokens + self.output_tokens)
        return self.billable_tokens


def parse_bounded_jsonl_objects(
    source: str | bytes,
    *,
    max_bytes: int = MAX_USAGE_ARTIFACT_BYTES,
    max_events: int = MAX_USAGE_ARTIFACT_EVENTS,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Parse a bounded JSONL artifact without retaining non-object events."""

    data = source.encode("utf-8") if isinstance(source, str) else source
    if not isinstance(data, bytes):
        raise LifecycleError("invalid-usage-artifact", "usage artifact must be text or bytes")
    if len(data) > max_bytes:
        raise LifecycleError("usage-artifact-too-large", "usage artifact exceeds the declared maximum")
    events: list[dict[str, Any]] = []
    for line in data.splitlines():
        if not line.strip(b" \t\r" if strict else None):
            continue
        if len(line) > MAX_USAGE_EVENT_BYTES:
            raise LifecycleError("usage-event-too-large", "usage event exceeds the portable maximum")
        if len(events) >= max_events:
            raise LifecycleError("usage-event-limit-exceeded", "usage artifact contains too many events")
        try:
            value = load_json_object(line) if strict else json.loads(line)
        except RecursionError as error:
            raise LifecycleError("usage-event-depth-exceeded", "usage event is nested too deeply") from error
        except (UnicodeDecodeError, json.JSONDecodeError, LifecycleError) as error:
            raise LifecycleError("invalid-usage-artifact-json", "usage artifact contains invalid JSON") from error
        if not isinstance(value, dict):
            raise LifecycleError("invalid-usage-artifact-event", "usage artifact events must be objects")
        if _container_depth(value) > MAX_USAGE_EVENT_DEPTH:
            raise LifecycleError("usage-event-depth-exceeded", "usage event is nested too deeply")
        events.append(value)
    return events


def safe_session_identifier(value: Any) -> str | None:
    """Return a bounded opaque id, rejecting path and secret-shaped values."""

    if not isinstance(value, str) or not _SAFE_SESSION_ID.fullmatch(value):
        return None
    lowered = value.lower()
    if any(marker in lowered for marker in ("bearer", "token", "secret", "password", "private-key")):
        return None
    return value


def normalize_token_snapshot(
    values: dict[str, Any],
    aliases: dict[str, tuple[str, ...]],
    *,
    tool_calls: int,
    wall_seconds: float,
    session_id: str | None,
    event_count: int,
) -> NormalizedUsage:
    """Retain measured zeros and derive totals only from complete input/output pairs."""
    counters = _measurements(values, aliases)
    if "input_tokens" in counters and "output_tokens" in counters:
        total = counters["input_tokens"] + counters["output_tokens"]
        total += counters.get("cache_read", 0) + counters.get("cache_write", 0)
        counters["billable_tokens"] = max(total, counters.get("billable_tokens", 0))
    return NormalizedUsage(
        input_tokens=counters.get("input_tokens", 0),
        output_tokens=counters.get("output_tokens", 0),
        billable_tokens=counters.get("billable_tokens", 0),
        counter_availability=frozenset(counters),
        tool_calls=tool_calls,
        wall_seconds=max(0.0, wall_seconds),
        session_id=session_id,
        event_count=event_count,
    )


def parse_stream_json_usage(
    source: str | bytes,
    *,
    direct_receipt: bool,
    result_types: set[str] | frozenset[str],
    usage_container_keys: tuple[str, ...],
    input_token_keys: tuple[str, ...],
    output_token_keys: tuple[str, ...],
    total_token_keys: tuple[str, ...],
    context_byte_keys: tuple[str, ...],
    wall_seconds: float = 0.0,
    max_bytes: int = MAX_USAGE_ARTIFACT_BYTES,
) -> NormalizedUsage:
    events = parse_bounded_jsonl_objects(source, max_bytes=max_bytes, strict=True)
    if not events:
        raise LifecycleError("usage-terminal-result-missing", "stream-json artifact is empty")
    aliases = {
        "input_tokens": input_token_keys,
        "output_tokens": output_token_keys,
        "billable_tokens": total_token_keys,
        "cumulative_context_bytes": context_byte_keys,
    }
    identity: str | None = None
    tool_calls = 0
    counters: dict[str, int] = {}
    snapshot: dict[str, int] = {}
    final: dict[str, int] = {}
    for index, event in enumerate(events):
        kind = _checked_event_type(event, result_types)
        if kind in result_types and index != len(events) - 1:
            raise LifecycleError("usage-terminal-result-invalid", "unexpected event after terminal result")
        identity = _session_id(event, identity)
        tool_calls += _tool_call_count(event)
        if direct_receipt:
            # Prefer primary keys within an event and the latest measurement across events.
            for key in reversed(usage_container_keys):
                if isinstance(values := event.get(key), dict):
                    counters.update(_measurements(values, aliases))
        else:
            measured = _calibration_snapshot(event, usage_container_keys, aliases)
            if measured is not None:
                snapshot = measured
                if kind in result_types:
                    final = snapshot
    if events[-1].get("type") not in result_types:
        raise LifecycleError("usage-terminal-result-missing", "expected a terminal result event")
    if not direct_receipt:
        counters = final or snapshot
        # BudgetTracker reads the selected snapshot before receipt serialization.
        if "input_tokens" in counters and "output_tokens" in counters:
            pair_total = counters["input_tokens"] + counters["output_tokens"]
            counters["billable_tokens"] = max(counters.get("billable_tokens", 0), pair_total)
    return NormalizedUsage(
        input_tokens=counters.get("input_tokens", 0),
        output_tokens=counters.get("output_tokens", 0),
        billable_tokens=counters.get("billable_tokens", 0),
        cumulative_context_bytes=counters.get("cumulative_context_bytes"),
        cumulative_context_bytes_source="host-jsonl" if "cumulative_context_bytes" in counters else None,
        tool_calls=tool_calls,
        wall_seconds=max(0.0, round(_duration_seconds(events[-1]) or wall_seconds, 3)),
        session_id=safe_session_identifier(identity),
        event_count=len(events),
        counter_availability=frozenset(counters),
        direct_receipt=direct_receipt,
    )


def _checked_event_type(event: dict[str, Any], result_types: set[str] | frozenset[str]) -> str | None:
    kind = event.get("type")
    if "type" in event and (not isinstance(kind, str) or not kind or any(c.isspace() for c in kind)):
        raise LifecycleError("invalid-usage-artifact-event", "invalid event type")
    if kind == "error" or ((kind in result_types or not kind) and _terminal_event_failed(event)):
        raise LifecycleError("usage-terminal-result-failed", "stream-json reports failure")
    return kind


def _terminal_event_failed(event: dict[str, Any]) -> bool:
    for key in ("status", "state"):
        if key in event and str(event[key]).strip().lower() not in {"success", "succeeded", "completed", "ok", "pass"}:
            return True
    for key in ("error", "errorMessage", "error_message", "failure", "failureReason", "failure_reason"):
        if key in event and event[key] is not None and event[key] is not False:
            return True
    return any(event.get(key, True) is not True for key in ("success", "ok")) or any(
        event.get(key, False) is not False for key in ("failed", "is_error", "isError")
    )


def _stream_counter(value: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        item = value.get(key)
        if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
            return item
        if isinstance(item, float) and item.is_integer() and item >= 0:
            return int(item)
    return None


def _calibration_snapshot(
    event: dict[str, Any], keys: tuple[str, ...], aliases: dict[str, tuple[str, ...]]
) -> dict[str, int] | None:
    # Metadata may enrich an eligible primary snapshot but cannot grant calibration.
    for key in keys:
        if isinstance(values := event.get(key), dict):
            snapshot = _measurements(values, aliases)
            if _eligible_snapshot(snapshot) and key == keys[0]:
                for other in keys[1:]:
                    if isinstance(extra := event.get(other), dict):
                        snapshot = _measurements(extra, aliases) | snapshot
            return snapshot
    return None


def _eligible_snapshot(snapshot: dict[str, int]) -> bool:
    return bool(snapshot.get("cumulative_context_bytes")) and any(
        snapshot.get(k) for k in ("input_tokens", "output_tokens", "billable_tokens")
    )


def _measurements(values: dict[str, Any], aliases: dict[str, tuple[str, ...]]) -> dict[str, int]:
    return {name: value for name, keys in aliases.items() if (value := _stream_counter(values, keys)) is not None}


def _session_id(event: dict[str, Any], current: str | None) -> str | None:
    for key in ("session_id", "sessionId", "sessionID", "conversation_id", "conversationId"):
        value = event.get(key)
        if isinstance(value, str) and value:
            if current is not None and current != value:
                raise LifecycleError("usage-session-mismatch", "stream contains multiple sessions")
            current = value
    return current


def _duration_seconds(event: dict[str, Any]) -> float:
    value = event.get("duration_ms")
    return float(value) / 1000 if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0.0


def _tool_call_count(event: dict[str, Any]) -> int:
    if event.get("type") in {"tool_use", "tool_call", "tool.call", "tool.started"}:
        return 1
    calls = event.get("tool_calls")
    return len(calls) if isinstance(calls, list) else 0


def build_model_usage_sidecar(
    *,
    usage: NormalizedUsage,
    operation_id: str,
    adapter_id: str,
    host: str,
    model_class: str,
    provider_model_hash: str,
    route_decision_digest: str,
    source_bytes: bytes,
    source_format: str,
    source_kind: str,
    normalizer_status: str,
    normalizer_digest: str,
) -> dict[str, Any]:
    """Build the canonical model-usage receipt as a path-free sidecar."""

    for name, value in (
        ("operation_id", operation_id),
        ("adapter_id", adapter_id),
        ("host", host),
        ("model_class", model_class),
    ):
        if not isinstance(value, str) or not value:
            raise LifecycleError("invalid-usage-sidecar-binding", f"{name} is required")
    _require_digest(provider_model_hash, "provider_model_hash")
    _require_digest(route_decision_digest, "route_decision_digest")
    _require_digest(normalizer_digest, "normalizer_digest")
    if source_format not in USAGE_ARTIFACT_FORMATS:
        raise LifecycleError("invalid-usage-artifact-format", "source_format is unsupported")
    if source_kind not in {"host", "fixture", "core-estimate"}:
        raise LifecycleError("invalid-usage-artifact-source", "source_kind is unsupported")
    if normalizer_status not in USAGE_NORMALIZER_STATUSES:
        raise LifecycleError("invalid-usage-normalizer-status", "normalizer_status is unsupported")
    if source_kind != "host" and normalizer_status == "QUALIFIED":
        raise LifecycleError("invalid-usage-normalizer-attestation", "qualified normalizers require host evidence")
    if len(source_bytes) > MAX_USAGE_ARTIFACT_BYTES:
        raise LifecycleError(
            "usage-artifact-too-large",
            "usage artifact exceeds the portable maximum",
            {"bytes": len(source_bytes), "limit": MAX_USAGE_ARTIFACT_BYTES},
        )

    accepted = source_kind == "host" and normalizer_status == "QUALIFIED"
    body = {
        "schemaVersion": "agent-lifecycle-model-usage-receipt.v1",
        "operationId": operation_id,
        "adapterId": adapter_id,
        "host": host,
        "modelClass": model_class,
        "providerModelHash": provider_model_hash,
        "routeDecisionDigest": route_decision_digest,
        "usage": usage.to_model_usage(),
        "attestation": {
            "source": source_kind,
            "status": "ATTESTED" if accepted else "ESTIMATED",
            "acceptedForS1S2": accepted,
        },
        "sourceArtifact": {
            "sha256": sha256_hex(source_bytes),
            "bytes": len(source_bytes),
            "format": source_format,
        },
        "normalizer": {
            "contract": USAGE_NORMALIZER_CONTRACT,
            "status": normalizer_status,
            "digest": normalizer_digest,
            "acceptedForS1S2": accepted,
        },
        "productionPromotionClaimed": False,
    }
    warnings = usage.missing_counter_warnings()
    if warnings:
        body["warnings"] = warnings
    return {**body, "receiptDigest": canonical_digest(body)}


def build_conservative_usage_estimate(
    *,
    operation_id: str,
    adapter_id: str,
    host: str,
    model_class: str,
    provider_model_hash: str,
    route_decision_digest: str,
    source_bytes: bytes,
    source_format: str = "stream-jsonl",
) -> dict[str, Any]:
    """Estimate at one token per byte so the fallback cannot undercount text."""

    estimated_tokens = max(1, len(source_bytes))
    usage = NormalizedUsage(
        input_tokens=estimated_tokens,
        billable_tokens=estimated_tokens,
        cumulative_context_bytes=len(source_bytes),
    )
    return build_model_usage_sidecar(
        usage=usage,
        operation_id=operation_id,
        adapter_id=adapter_id,
        host=host,
        model_class=model_class,
        provider_model_hash=provider_model_hash,
        route_decision_digest=route_decision_digest,
        source_bytes=source_bytes,
        source_format=source_format,
        source_kind="core-estimate",
        normalizer_status="UNSUPPORTED",
        normalizer_digest=canonical_digest({"contract": "core-conservative-usage-estimate.v1"}),
    )


def validate_usage_normalization_profile(
    profile: Any,
    *,
    adapter_id: str | None,
    host: str | None,
) -> dict[str, Any]:
    """Validate a descriptor declaration without loading adapter code."""

    blockers: list[dict[str, Any]] = []
    if profile is None:
        return _profile_validation("UNSUPPORTED", blockers, profile)
    if not isinstance(profile, dict):
        blockers.append({"code": "adapter-usage-normalization-type", "message": "usageNormalization must be an object"})
        return _profile_validation(None, blockers, profile)
    if profile.get("contract") != USAGE_NORMALIZER_CONTRACT:
        blockers.append(
            {"code": "adapter-usage-normalization-contract", "message": "usageNormalization contract is unsupported"}
        )
    status = profile.get("status")
    if status not in USAGE_NORMALIZER_STATUSES:
        blockers.append(
            {"code": "adapter-usage-normalization-status", "message": "usageNormalization status is invalid"}
        )
    accepted = profile.get("acceptedForS1S2")
    if not isinstance(accepted, bool):
        blockers.append(
            {"code": "adapter-usage-normalization-acceptance", "message": "acceptedForS1S2 must be boolean"}
        )
    elif accepted is not (status == "QUALIFIED"):
        blockers.append(
            {
                "code": "adapter-usage-normalization-acceptance",
                "message": "only QUALIFIED normalizers may be accepted for S1/S2",
            }
        )

    if status == "UNSUPPORTED":
        if not isinstance(profile.get("reason"), str) or not profile.get("reason"):
            blockers.append(
                {"code": "adapter-usage-normalization-reason", "message": "UNSUPPORTED normalizers require a reason"}
            )
        return _profile_validation(status, blockers, profile)

    expected_path = f"adapters/{adapter_id}/usage_normalizer.py" if adapter_id else None
    path = profile.get("path")
    if not _safe_relative_path(path) or path != expected_path:
        blockers.append(
            {
                "code": "adapter-usage-normalization-path",
                "message": "usageNormalization path must be the adapter-local normalizer",
                "expected": expected_path,
            }
        )
    if profile.get("artifactFormat") not in USAGE_ARTIFACT_FORMATS:
        blockers.append({"code": "adapter-usage-normalization-format", "message": "artifactFormat is unsupported"})
    byte_limit = profile.get("maxArtifactBytes")
    if (
        not isinstance(byte_limit, int)
        or isinstance(byte_limit, bool)
        or not 0 < byte_limit <= MAX_USAGE_ARTIFACT_BYTES
    ):
        blockers.append(
            {
                "code": "adapter-usage-normalization-byte-limit",
                "message": "maxArtifactBytes must be within the portable limit",
            }
        )
    if status == "QUALIFIED":
        host_range = profile.get("qualifiedHostRange")
        if not isinstance(host_range, dict) or host_range.get("host") != host:
            blockers.append(
                {
                    "code": "adapter-usage-normalization-host-range",
                    "message": "QUALIFIED normalizers require a matching host range",
                }
            )
        evidence = profile.get("qualificationEvidence")
        if (
            not isinstance(evidence, list)
            or not evidence
            or not all(isinstance(item, str) and item for item in evidence)
        ):
            blockers.append(
                {"code": "adapter-usage-normalization-evidence", "message": "QUALIFIED normalizers require evidence"}
            )
    return _profile_validation(status if isinstance(status, str) else None, blockers, profile)


def _profile_validation(status: str | None, blockers: list[dict[str, Any]], profile: Any) -> dict[str, Any]:
    body = {
        "schemaVersion": "agent-adapter-usage-normalization-validation.v1",
        "status": "PASS" if not blockers else "FAIL",
        "declaredStatus": status,
        "blockers": blockers,
        "productionPromotionClaimed": False,
    }
    if isinstance(profile, dict):
        body["profileDigest"] = canonical_digest(profile)
    return body


def _safe_relative_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and ".." not in path.parts


def _container_depth(value: Any) -> int:
    maximum = 0
    pending: list[tuple[Any, int]] = [(value, 0)]
    while pending:
        item, parent_depth = pending.pop()
        if isinstance(item, dict):
            depth = parent_depth + 1
            maximum = max(maximum, depth)
            pending.extend((child, depth) for child in item.values())
        elif isinstance(item, list):
            depth = parent_depth + 1
            maximum = max(maximum, depth)
            pending.extend((child, depth) for child in item)
    return maximum


def _require_digest(value: str, name: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value.lower())
    ):
        raise LifecycleError("invalid-usage-sidecar-binding", f"{name} must be a SHA-256 digest")


def _non_negative_int(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0
