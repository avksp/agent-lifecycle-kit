"""Create-only artifact authoring over existing canonical and task validators."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import (
    LifecycleError,
    canonical_digest,
    read_json_object,
    write_json_create,
)
from agent_lifecycle.contracts.artifact_authoring_schemas import (
    AUTHORING_REQUEST,
    obligation_coverage,
    validate_authoring_request,
)
from agent_lifecycle.contracts.canonical import load_json_object, prepare_json_object
from agent_lifecycle.contracts.evidence_receipt_schemas import (
    validate_evidence_receipt_shape,
)
from agent_lifecycle.contracts.redaction import (
    is_sensitive_key,
    redact_text_with_stats,
    redact_value,
)
from agent_lifecycle.contracts.workflow_state_schemas import validate_workflow_state
from agent_lifecycle.workflow.reviews import (
    task_result_freshness_required,
    validate_task_result,
)


def build_authored_artifact(
    value: dict[str, Any],
    *,
    kind: str,
    redact_advisory: bool = False,
    state: dict[str, Any] | None = None,
    state_path: Path | None = None,
    task_id: str | None = None,
    repository_root: Path | None = None,
) -> dict[str, Any]:
    request = validate_authoring_request(
        {"schemaVersion": AUTHORING_REQUEST, "kind": kind, "value": value, "redactAdvisory": redact_advisory}
    )
    # Copy through the shared JSON boundary; never mutate caller-owned values.
    result = load_json_object(prepare_json_object(request["value"]))
    coverage = obligation_coverage(result) if kind == "json" and not redact_advisory else None
    location = _sensitive_location(result, "$", coverage)
    if location and (kind != "json" or not redact_advisory or result.get("authorityClaimed") is not False):
        raise LifecycleError(
            "artifact-sensitive-input", "Sensitive bound input must not be rewritten", {"fieldPath": location}
        )
    if kind == "json" and redact_advisory:
        if result.get("authorityClaimed") is not False:
            raise LifecycleError("artifact-sensitive-input", "Redaction requires explicit advisory input")
        result, _changed = redact_value(result)
    if redact_advisory and kind != "json":
        raise LifecycleError("artifact-sensitive-input", "Only explicit advisory JSON may be redacted")
    if kind == "task-result":
        state, repository_root = _authoring_context(state_path, state, repository_root)
        result = _task_result(result, state, task_id, repository_root, state_path)
        if state_path is not None:
            from agent_lifecycle.workflow.state import load_state

            if canonical_digest(load_state(state_path)) != canonical_digest(state):
                raise LifecycleError("task-snapshot-authority-mismatch", "Task state changed during authoring")
    elif kind == "evidence":
        result = _evidence(result)
    prepare_json_object(result)
    return result


def _sensitive_location(value: Any, path: str, coverage: dict | None) -> str | None:
    """Only expose fixed structural labels and zero-based canonical ordinals."""
    if isinstance(value, dict):
        for index, (key, item) in enumerate(value.items()):
            segment = "." + key if key in {"terminalEvidence", "coverage", "findings", "evidence"} else f"{{{index}}}"
            child = path + segment
            if is_sensitive_key(key) and not (value is coverage and key.endswith("-KEY")):
                return child
            if found := _sensitive_location(item, child, coverage):
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if found := _sensitive_location(item, f"{path}[{index}]", coverage):
                return found
    elif isinstance(value, str) and redact_text_with_stats(value)[2]["secretLikeMarkersRedacted"]:
        return path
    return None


def _bind(value: dict[str, Any], field: str, expected: Any) -> None:
    if field in value and canonical_digest(value[field]) != canonical_digest(expected):
        raise LifecycleError("artifact-lineage-mismatch", "Supplied artifact lineage differs")
    value[field] = expected


def _managed_authoring(state: dict[str, Any]) -> bool:
    from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7

    return state.get("schemaVersion") == WORKFLOW_STATE_V7 and (
        "manifestPath" in state
        or "packetSet" in state
        or any(op.get("eventType") == "plan-adopted" for op in state.get("operationLedger", {}).values())
        or (
            state.get("planDigest") not in (None, "", "0" * 64)
            and any("gitMetaPins" in task for task in state["tasks"])
        )
    )


def _authoring_context(
    state_path: Path | None, state: dict[str, Any] | None, repository_root: Path | None
) -> tuple[dict[str, Any] | None, Path | None]:
    from agent_lifecycle.workflow.artifacts import package_root
    from agent_lifecycle.workflow.state import load_state

    if state_path is None:
        if state is None:
            return None, repository_root
        validate_workflow_state(state)
        if _managed_authoring(state):
            raise LifecycleError(
                "task-snapshot-state-path-required", "Managed authoring requires the selected state path"
            )
        return state, repository_root
    current = load_state(state_path)
    root = package_root(state_path, current)
    if (state is not None and canonical_digest(state) != canonical_digest(current)) or (
        repository_root is not None and repository_root.resolve() != root.resolve()
    ):
        raise LifecycleError("task-snapshot-authority-mismatch", "Task authoring requires the selected state and root")
    return current, root


def _task_result(
    result: dict[str, Any],
    state: dict[str, Any] | None,
    task_id: str | None,
    root: Path | None,
    state_path: Path | None,
) -> dict[str, Any]:
    if state is None or not task_id or root is None:
        raise LifecycleError("artifact-state-required", "Task authoring requires state, task and repository root")
    tasks = [item for item in state["tasks"] if item["id"] == task_id]
    if len(tasks) != 1 or tasks[0].get("status") != "RUNNING":
        raise LifecycleError("artifact-task-not-running", "Task authoring requires the current running task")
    task = tasks[0]
    for field, expected in {
        "schemaVersion": "agent-task-result.v2",
        "runId": state["runId"],
        "taskId": task_id,
        "attempt": task["attempt"],
        "planDigest": state["planDigest"],
        "sourceRevision": state["sourceRevision"],
        "taskPacketHash": task.get("packet", {}).get("sha256"),
    }.items():
        _bind(result, field, expected)
    validate_task_result(
        state,
        task,
        result,
        {"sha256": canonical_digest(result)},
        repository_root=root,
        require_freshness=task_result_freshness_required(state) or _managed_authoring(state),
        snapshot_path=state_path,
        allow_non_accepting_outcome=True,
    )
    return result


def _evidence(result: dict[str, Any]) -> dict[str, Any]:
    producer = result.get("producer")
    if not isinstance(producer, dict) or producer.get("guarantee") != "DECLARED":
        raise LifecycleError("artifact-attestation-unavailable", "Authoring cannot issue attested evidence")
    _bind(result, "payloadDigest", canonical_digest(result.get("payload")))
    _bind(
        result,
        "receiptDigest",
        canonical_digest({key: value for key, value in result.items() if key != "receiptDigest"}),
    )
    return validate_evidence_receipt_shape(result)


def create_artifact(path: Path, value: dict[str, Any]) -> dict[str, Any]:
    """Store only a fully prepared value; exclusive creation is the final guard."""
    prepare_json_object(value)
    write_json_create(path, value)
    return artifact_summary(path, value)


def artifact_summary(path: Path, value: dict[str, Any]) -> dict[str, Any]:
    return {
        "schemaVersion": "agent-artifact-display-summary.v1",
        "status": "PASS",
        "artifact": {"path": str(path), "digest": canonical_digest(value)},
        "authoritative": False,
        "authorityClaimed": False,
        "nativeAcceptanceClaimed": False,
    }


def inspect_artifact(path: Path, *, max_display_bytes: int = 8192) -> dict[str, Any]:
    if type(max_display_bytes) is not int or not 256 <= max_display_bytes <= 65536:
        raise LifecycleError("artifact-display-cap-invalid", "Display cap must be between 256 and 65536 bytes")
    value = read_json_object(path)
    # Inspection must not print credentials that an older external writer stored.
    sanitized, redacted = redact_value(value)
    pretty = json.dumps(sanitized, ensure_ascii=False, indent=2).encode()
    display = pretty[:max_display_bytes].decode("utf-8", errors="ignore")
    return {
        **artifact_summary(path, value),
        "display": display,
        "displayRedacted": redacted,
        "displayTruncated": len(pretty) > max_display_bytes,
        "omittedDisplayBytes": max(0, len(pretty) - len(display.encode())),
    }
