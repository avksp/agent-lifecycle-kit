"""Workflow state loading, validation and atomic persistence."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.canonical import canonical_bytes, canonical_digest, prepare_json_object
from agent_lifecycle.contracts.persistence import replace_private_json as write_json_replace_private
from agent_lifecycle.contracts.workflow_state_authority import (
    BLOCKER_RECOVERY_ROUTES as BLOCKER_RECOVERY_ROUTES,
)
from agent_lifecycle.contracts.workflow_state_authority import (
    read_workflow_authority,
)
from agent_lifecycle.contracts.workflow_state_authority import (
    require_storage_root as require_storage_root,
)
from agent_lifecycle.contracts.workflow_state_authority import (
    storage_root_for_state as storage_root_for_state,
)
from agent_lifecycle.contracts.workflow_state_authority import (
    validate_typed_blocker as validate_typed_blocker,
)

TERMINAL_PHASES = {"COMPLETE", "FAILED", "CANCELLED"}
EXECUTION_PHASES = {"RUNNING", "STEP_REVIEW", "REMEDIATING"}
EXTERNAL_ACTION_PHASES = {"RUNNING", "FINAL_AUDIT", "STEP_REVIEW", "REMEDIATING"}


def now_iso(*, timespec: str = "seconds") -> str:
    return datetime.now(UTC).isoformat(timespec=timespec).replace("+00:00", "Z")


_AUTHORIZATION_REFUSALS = {
    "authorization-required": "workflow mutation requires execution authorization",
    "authorization-invalid": "workflow authorization expiry is invalid",
    "authorization-expired": "workflow execution authorization has expired",
}
_ACTIVE_ATTEMPT_STATUSES = {"RUNNING", "VERIFYING"}


def _absolute_deadline(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return deadline if deadline.utcoffset() is not None else None


def _authorization_window(state: dict[str, Any], observed_at: datetime) -> tuple[datetime | None, str | None]:
    authorization = state.get("authorization")
    if not isinstance(authorization, dict) or authorization.get("granted") is not True:
        return None, "authorization-required"
    expires = authorization.get("expiresAt")
    if expires is None:
        return None, None
    deadline = _absolute_deadline(expires)
    if deadline is None:
        return None, "authorization-invalid"
    return deadline, "authorization-expired" if observed_at >= deadline else None


def require_not_cancelled(state: dict[str, Any]) -> None:
    if state.get("phase") == "CANCELLED":
        raise LifecycleError("terminal-run", "Cancelled workflow cannot authorize work or transition")


def require_current_authorization(state: dict[str, Any]) -> None:
    """Honor revocation and a consumed receipt's expiry on every mutation."""
    require_not_cancelled(state)
    _, refusal = _authorization_window(state, datetime.now(UTC))
    if refusal is not None:
        raise LifecycleError(refusal, _AUTHORIZATION_REFUSALS[refusal])


def effective_deadline(
    state: dict[str, Any],
    *,
    task: dict[str, Any] | None = None,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Describe native clocks without converting technical limits into permission guards."""
    now = datetime.now(UTC) if observed_at is None else observed_at
    authorization, refusal = _authorization_window(state, now)
    run = _absolute_deadline(state.get("runDeadlineAt"))
    attempt = None
    if task is not None and task.get("status") in _ACTIVE_ATTEMPT_STATUSES:
        attempt = _absolute_deadline(task.get("attemptDeadlineAt"))
    candidates = [
        (instant, source)
        for instant, source in ((authorization, "authorization"), (run, "run"), (attempt, "attempt"))
        if instant is not None
    ]
    deadline, source = min(candidates, key=lambda candidate: candidate[0]) if candidates else (None, None)
    return {
        "effectiveDeadlineAt": deadline.astimezone(UTC).isoformat().replace("+00:00", "Z") if deadline else None,
        "effectiveDeadlineSource": source,
        "authorizationRefusalCode": refusal,
        "technicalDeadlineExpired": any(instant is not None and now >= instant for instant in (run, attempt)),
    }


def load_state(path: Path) -> dict[str, Any]:
    return read_workflow_authority(path)


def state_identity(path: Path, state: dict[str, Any]) -> dict[str, Any]:
    data = canonical_bytes(state) + b"\n"
    return {
        "path": path.as_posix(),
        "sha256": canonical_digest(state),
        "bytes": len(data),
        "stateRevision": state["stateRevision"],
    }


def require_expected_revision(state: dict[str, Any], expected_revision: int) -> None:
    if state["stateRevision"] != expected_revision:
        raise LifecycleError(
            "state-revision-mismatch",
            "workflow state revision mismatch",
            {"expected": expected_revision, "actual": state["stateRevision"]},
        )


def require_operation_unused(state: dict[str, Any], operation_id: str) -> None:
    ledger = state.get("operationLedger", {})
    if not isinstance(ledger, dict):
        raise LifecycleError("invalid-workflow-state", "operationLedger must be an object")
    if operation_id in ledger:
        raise LifecycleError("duplicate-operation", f"operation already recorded: {operation_id}")


def record_operation(state: dict[str, Any], *, operation_id: str, event_type: str) -> None:
    ledger = state.setdefault("operationLedger", {})
    if not isinstance(ledger, dict):
        raise LifecycleError("invalid-workflow-state", "operationLedger must be an object")
    ledger[operation_id] = {
        "stateRevision": state["stateRevision"],
        "eventType": event_type,
        "recordedAt": now_iso(timespec="microseconds"),
    }


def deadline_after(started_at: str, seconds: int) -> str:
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise LifecycleError("invalid-timestamp", f"invalid timestamp: {started_at}") from exc
    return (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


GIT_META_PINS_FIELD = "gitMetaPins"
GIT_META_PINS_CHANGED_NEXT_ACTION = "restore the original git metadata or re-run start"
_GIT_META_PIN_DIGEST = re.compile(r"[0-9a-f]{64}")


def record_git_meta_pins(task: dict[str, Any], repository_root: Path) -> dict[str, str | None]:
    """Pin the repository-local Git metadata that shapes Git reports on the task's state."""

    from agent_lifecycle.changesets.git_meta import capture_git_meta_pins

    pins = capture_git_meta_pins(repository_root)
    task[GIT_META_PINS_FIELD] = dict(pins)
    return pins


def require_git_meta_pins(task: dict[str, Any], repository_root: Path) -> None:
    """Refuse a task result when Git metadata pinned at task start no longer matches.

    An attempt without pins started before pinning was available and is not
    checked; once a task carries pins every pinned path must still hash to the
    recorded value (``None`` records an absent file).
    """

    if GIT_META_PINS_FIELD not in task:
        return

    from agent_lifecycle.changesets.git_meta import GIT_META_PIN_PATHS, capture_git_meta_pins

    pinned = task[GIT_META_PINS_FIELD]
    if (
        not isinstance(pinned, dict)
        or pinned.keys() != set(GIT_META_PIN_PATHS)
        or any(
            value is not None and (not isinstance(value, str) or _GIT_META_PIN_DIGEST.fullmatch(value) is None)
            for value in pinned.values()
        )
    ):
        raise LifecycleError(
            "git-meta-pins-invalid",
            "the task has a malformed Git metadata pin record",
            {"taskId": task.get("id")},
        )
    current = capture_git_meta_pins(repository_root)
    changed = sorted(path for path in GIT_META_PIN_PATHS if pinned[path] != current[path])
    if changed:
        raise LifecycleError(
            "git-meta-pins-changed",
            "Git metadata that shapes Git reports changed since the task started",
            {"taskId": task.get("id"), "changed": changed, "nextAction": GIT_META_PINS_CHANGED_NEXT_ACTION},
        )


def write_state_replace(path: Path, state: dict[str, Any]) -> None:
    prepare_json_object(state, label="prospective workflow state")
    write_json_replace_private(path, state)


_USAGE_WARNING_CODES = {"model-usage-unavailable", "model-usage-token-overrun"}


def _usage_warning_codes(task: dict[str, Any]) -> list[str]:
    receipt = task.get("modelUsageReceipt")
    if not isinstance(receipt, dict):
        return []
    codes: set[str] = set()
    for validation_key in ("validation", "riskValidation"):
        validation = receipt.get(validation_key)
        if not isinstance(validation, dict):
            continue
        warnings = validation.get("warnings")
        if not isinstance(warnings, list):
            continue
        for warning in warnings:
            if not isinstance(warning, dict):
                continue
            code = warning.get("code")
            if isinstance(code, str) and code in _USAGE_WARNING_CODES:
                codes.add(code)
    return sorted(codes)


def summarize_state(path: Path, state: dict[str, Any]) -> dict[str, Any]:
    tasks = []
    for task in state["tasks"]:
        summary = {
            "id": task.get("id"),
            "status": task.get("status"),
            "attempt": task.get("attempt"),
            "dependsOn": task.get("dependsOn", []),
            "required": task.get("required", True),
        }
        usage_warning_codes = _usage_warning_codes(task)
        if usage_warning_codes:
            summary["usageWarningCodes"] = usage_warning_codes
        tasks.append(summary)
    return {
        "schemaVersion": "agent-workflow-status.v1",
        "identity": state_identity(path, state),
        "runId": state.get("runId"),
        "packageId": state.get("packageId"),
        "planRevision": state.get("planRevision"),
        "planDigest": state.get("planDigest"),
        "sourceRevision": state.get("sourceRevision"),
        "phase": state["phase"],
        "blocker": state.get("blocker"),
        "authorization": state.get("authorization"),
        "tasks": tasks,
    }
