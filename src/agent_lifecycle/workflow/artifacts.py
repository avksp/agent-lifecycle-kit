"""Workflow artifact path and identity helpers."""

from __future__ import annotations

import sys
from pathlib import Path, PureWindowsPath
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.authority_io import read_authority_bytes
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, canonical_bytes, load_json_object, sha256_hex
from agent_lifecycle.contracts.finding_check_schemas import (
    build_finding_check_evidence,
    validate_finding_check_evidence,
)
from agent_lifecycle.contracts.implementation_audit_validation import IMPLEMENTATION_AUDIT_SCHEMA
from agent_lifecycle.contracts.ownership_paths import output_path_exists
from agent_lifecycle.contracts.paths import normalize_repo_path, read_stable_repository_file
from agent_lifecycle.contracts.workflow_state_authority import workflow_package_root as package_root

STRUCTURED_RESULT_ARTIFACT_SCHEMA = "agent-workflow-structured-result-artifact.v1"


def artifact_path(task: dict[str, Any], role: str, attempt: int) -> str:
    artifacts = task.get("artifactPaths")
    if not isinstance(artifacts, dict) or not isinstance(artifacts.get(role), str):
        raise LifecycleError(
            "missing-artifact-template",
            f"task {task.get('id')} has no {role} artifact template",
        )
    return normalize_repo_path(artifacts[role].replace("{attempt}", str(attempt)))


def artifact_identity(root: Path, path: str, value: dict[str, Any]) -> dict[str, Any]:
    data = canonical_bytes(value) + b"\n"
    actual = read_authority_bytes(root / normalize_repo_path(path), root=root, max_bytes=MAX_JSON_INPUT_BYTES)
    if actual != data:
        raise LifecycleError(
            "non-canonical-artifact",
            f"artifact is not canonical JSON: {path}",
        )
    return {"path": path, "sha256": canonical_digest(value), "bytes": len(actual)}


def build_finding_check_evidence_artifact(
    binding: dict[str, Any],
    *,
    result: str,
    source_revision: str,
    evidence_ids: list[str],
) -> dict[str, Any]:
    """Build read-only evidence that can advance a finding-check binding."""

    return build_finding_check_evidence(
        binding,
        result=result,
        source_revision=source_revision,
        evidence_ids=evidence_ids,
    )


def validate_finding_check_evidence_artifact(
    evidence: dict[str, Any],
    *,
    binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate finding-check evidence without executing the referenced check."""

    return validate_finding_check_evidence(evidence, binding)


def build_structured_result_artifact(
    *,
    run_id: str,
    package_id: str,
    task_id: str,
    attempt: int,
    plan_digest: str,
    source_revision: str,
    lock_digest: str | None,
    operation_id: str,
    selection: dict[str, Any],
    validation: dict[str, Any],
    output: dict[str, Any],
) -> dict[str, Any]:
    """Build a portable result artifact that remains advisory to workflow acceptance."""

    body = {
        "schemaVersion": STRUCTURED_RESULT_ARTIFACT_SCHEMA,
        "runId": run_id,
        "packageId": package_id,
        "taskId": task_id,
        "attempt": attempt,
        "planDigest": plan_digest,
        "sourceRevision": source_revision,
        "lockDigest": lock_digest,
        "operationId": operation_id,
        "selection": dict(selection),
        "validation": dict(validation),
        "output": dict(output),
        "authorityClaimed": False,
        "productionPromotionClaimed": False,
    }
    return {**body, "artifactDigest": canonical_digest(body)}


def validate_structured_result_artifact(
    artifact: dict[str, Any], *, expected: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Validate structured-result lineage without accepting the workflow task."""

    blockers: list[dict[str, Any]] = []
    if artifact.get("schemaVersion") != STRUCTURED_RESULT_ARTIFACT_SCHEMA:
        blockers.append({"code": "structured-result-artifact-schema"})
    if artifact.get("authorityClaimed") is not False or artifact.get("productionPromotionClaimed") is not False:
        blockers.append({"code": "structured-result-artifact-authority"})
    for field in ("runId", "packageId", "taskId", "planDigest", "sourceRevision", "operationId"):
        if not isinstance(artifact.get(field), str) or not artifact[field]:
            blockers.append({"code": "structured-result-artifact-lineage", "field": field})
    if (
        not isinstance(artifact.get("attempt"), int)
        or isinstance(artifact.get("attempt"), bool)
        or artifact["attempt"] < 1
    ):
        blockers.append({"code": "structured-result-artifact-attempt"})
    for key, value in (expected or {}).items():
        if artifact.get(key) != value:
            blockers.append({"code": "structured-result-artifact-lineage-mismatch", "field": key})
    selection = artifact.get("selection")
    validation = artifact.get("validation")
    output = artifact.get("output")
    if not isinstance(selection, dict) or selection.get("status") != "PASS":
        blockers.append({"code": "structured-result-artifact-selection"})
    if not isinstance(validation, dict) or validation.get("status") != "PASS":
        blockers.append({"code": "structured-result-artifact-validation"})
    if not isinstance(output, dict):
        blockers.append({"code": "structured-result-artifact-output"})
    expected_digest = canonical_digest({key: value for key, value in artifact.items() if key != "artifactDigest"})
    if artifact.get("artifactDigest") != expected_digest:
        blockers.append({"code": "structured-result-artifact-digest"})
    body = {
        "schemaVersion": "agent-workflow-structured-result-validation.v1",
        "status": "PASS" if not blockers else "FAIL",
        "taskId": artifact.get("taskId"),
        "operationId": artifact.get("operationId"),
        "blockers": blockers,
        "authorityClaimed": False,
        "productionPromotionClaimed": False,
    }
    return {**body, "validationDigest": canonical_digest(body)}


def evidence_artifact_path(path: Any, attempt: Any) -> str:
    if not isinstance(path, str):
        raise LifecycleError("evidence-contract-invalid", "evidence requires an artifactPath")
    if "{attempt}" not in path:
        return path
    if type(attempt) is not int or attempt < 1:
        raise LifecycleError("evidence-contract-invalid", "evidence path requires a current attempt")
    return path.replace("{attempt}", str(attempt))


def recorded_rework_identity(task: dict[str, Any], blocker: dict[str, Any]) -> dict[str, Any]:
    if (
        blocker.get("attempt") != task["attempt"]
        or blocker.get("taskId") != task["id"]
        or blocker.get("result") != task["result"]
    ):
        raise LifecycleError("prior-rework-invalid", "Recorded rework does not match the active attempt")
    return {**blocker["review"], "findingIds": blocker["findingIds"]}


def require_artifact_identity(root: Path, identity: dict[str, Any], *, label: str) -> dict[str, Any]:
    path = identity.get("path")
    if not isinstance(path, str):
        raise LifecycleError("artifact-identity-invalid", f"{label} identity has no path")
    artifact = root / normalize_repo_path(path, label=label)
    try:
        actual = read_authority_bytes(artifact, root=root, max_bytes=MAX_JSON_INPUT_BYTES)
    except OSError as exc:
        raise LifecycleError("archived-artifact-missing", f"{label} is missing", {"path": path}) from exc
    if len(actual) != identity.get("bytes"):
        raise LifecycleError("archived-artifact-changed", f"{label} byte size changed", {"path": path})
    value = load_json_object(actual, label=label)
    if canonical_digest(value) != identity.get("sha256") or canonical_bytes(value) + b"\n" != actual:
        raise LifecycleError("archived-artifact-changed", f"{label} content changed", {"path": path})
    return value


def validate_attempt_history(state_path: Path, state: dict[str, Any], task: dict[str, Any]) -> None:
    for entry, _, _, report in read_attempt_history(state_path, state, task):
        # A linked worker's file inventory never includes receipts held by the controller.
        if (
            ("sourceWorktreeBinding" not in entry and "sourceWorktreeBinding" not in task)
            or not report
            or report.get("schemaVersion") != IMPLEMENTATION_AUDIT_SCHEMA
        ):
            continue
        evidence = report.get("evidence")
        supplied = evidence.get("suppliedEvidence") if isinstance(evidence, dict) else None
        if not isinstance(supplied, list):
            continue
        root = package_root(state_path, state)
        for item in supplied:
            if isinstance(item, dict) and item.get("validationStatus") == "PASS" and item.get("receiptDigest"):
                read_archived_receipt(root, item)


def read_archived_receipt(root: Path, item: dict[str, Any]) -> bytes:
    """Compare the controller's receipt to the archived audit, without admitting new evidence."""
    path = normalize_repo_path(item.get("path", ""))
    raw = read_stable_repository_file(root, path, max_bytes=262_144, label="archived receipt")
    if len(raw) != item.get("bytes") or sha256_hex(raw) != item.get("sha256"):
        raise LifecycleError("archived-artifact-changed", "Archived evidence differs from its audit")
    return raw


def read_attempt_history(
    state_path: Path, state: dict[str, Any], task: dict[str, Any]
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]]:
    return read_attempt_history_at_root(package_root(state_path, state), state, task)


def read_attempt_history_at_root(
    root: Path, state: dict[str, Any], task: dict[str, Any]
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]]:
    verified = []
    history = task.get("attemptHistory", [])
    if not isinstance(history, list):
        raise LifecycleError("task-attempt-history-invalid", "task attemptHistory must be an array")
    max_attempts = _max_task_attempts(state)
    if len(history) > max_attempts - 1:
        raise LifecycleError("task-attempt-history-invalid", "task attemptHistory exceeds the attempt budget")
    current_attempt = _task_attempt(task)
    history_start = task.get("attemptHistoryStart", 1)
    if (
        not isinstance(history_start, int)
        or isinstance(history_start, bool)
        or history_start < 1
        or history_start > max_attempts
        or ("attemptHistoryStart" in task and history_start > current_attempt)
    ):
        raise LifecycleError("task-attempt-history-invalid", "task attempt history start is invalid")
    previous_attempt = history_start - 1
    for entry in history:
        if not isinstance(entry, dict) or entry.get("schemaVersion") != "agent-task-attempt-history-entry.v1":
            raise LifecycleError("task-attempt-history-invalid", "task attempt history entry is invalid")
        attempt = entry.get("attempt")
        if (
            not isinstance(attempt, int)
            or isinstance(attempt, bool)
            or attempt != previous_attempt + 1
            or attempt > current_attempt
        ):
            raise LifecycleError(
                "task-attempt-history-invalid",
                "task attempt history must contain consecutive attempts starting at one",
            )
        _require_history_entry(state, task, entry)
        result = require_artifact_identity(root, entry.get("result", {}), label="archived task result")
        review = require_artifact_identity(root, entry.get("review", {}), label="archived task review")
        audit = entry.get("implementationAuditReport")
        report = (
            require_artifact_identity(root, audit, label="archived implementation audit") if audit is not None else None
        )
        verified.append((entry, result, review, report))
        previous_attempt = attempt
    return verified


def _require_history_entry(state: dict[str, Any], task: dict[str, Any], entry: dict[str, Any]) -> None:
    expected_lineage = {
        "runId": state.get("runId"),
        "packageId": state.get("packageId"),
        "taskId": task.get("id"),
        "planRevision": state.get("planRevision"),
        "planDigest": state.get("planDigest"),
        "sourceRevision": state.get("sourceRevision"),
    }
    if any(entry.get(key) != value for key, value in expected_lineage.items()):
        raise LifecycleError("task-attempt-history-lineage-mismatch", "task attempt history lineage changed")
    finding_ids = entry.get("findingIds")
    if (
        not isinstance(finding_ids, list)
        or not finding_ids
        or finding_ids != sorted(set(finding_ids))
        or any(not isinstance(item, str) or not item or len(item) > 256 for item in finding_ids)
        or len(finding_ids) > 128
    ):
        raise LifecycleError("task-attempt-history-invalid", "task attempt history finding IDs are invalid")
    if not isinstance(entry.get("archivedAt"), str) or not entry["archivedAt"]:
        raise LifecycleError("task-attempt-history-invalid", "task attempt history archive time is invalid")


def next_available_attempt(
    state_path: Path,
    state: dict[str, Any],
    task: dict[str, Any],
) -> int:
    max_attempts = _max_task_attempts(state)
    current = _task_attempt(task)
    for attempt in range(current + 1, max_attempts + 1):
        if not attempt_artifacts_exist(state_path, state, task, attempt):
            return attempt
        # Only the first slot of a new plan may skip occupied paths.
        if current:
            raise LifecycleError(
                "task-attempt-output-conflict",
                "Next attempt would leave a gap in the archived history",
                {"attempt": attempt, "maxTaskAttempts": max_attempts},
            )
    raise LifecycleError(
        "task-attempt-output-conflict",
        f"task {task.get('id')} has no unoccupied attempt artifact path",
        {"maxTaskAttempts": max_attempts},
    )


def _long_paths_enabled() -> bool | None:
    """Query the current process. A machine-wide setting alone cannot establish support."""
    if sys.platform != "win32":
        return None
    import ctypes

    try:
        enabled = ctypes.WinDLL("ntdll").RtlAreLongPathsEnabled
    except (AttributeError, OSError):
        return None
    enabled.argtypes = []
    enabled.restype = ctypes.c_ubyte
    return bool(enabled())


def _check_windows_output(path: PureWindowsPath, role: str) -> None:
    name = str(path)
    if name.startswith("\\\\?\\") or len(name.encode("utf-16-le")) // 2 < 260:
        return
    enabled = _long_paths_enabled()
    if enabled is None:
        raise LifecycleError(
            "task-output-path-limit-unknown",
            f"Cannot confirm Windows long path support for {role}. Use a shorter root or artifact template.",
        )
    if not enabled:
        raise LifecycleError(
            "task-output-path-too-long",
            f"The {role} path exceeds this Windows process's limit. Use a shorter project root or artifact template.",
        )


def attempt_artifacts_exist(
    state_path: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
) -> bool:
    artifacts = task.get("artifactPaths", {})
    if not isinstance(artifacts, dict):
        return False
    root = package_root(state_path, state)
    info = root.stat()
    for role, template in artifacts.items():
        if not isinstance(template, str):
            continue
        rendered = normalize_repo_path(template.replace("{attempt}", str(attempt)))
        if sys.platform == "win32":
            _check_windows_output(root / rendered, role)
        if output_path_exists(root, rendered, (info.st_dev, info.st_ino)):
            return True
    return False


def _max_task_attempts(state: dict[str, Any]) -> int:
    budgets = state.get("budgets")
    return task_attempt_limit(budgets if isinstance(budgets, dict) else {})


def task_attempt_limit(budgets: dict[str, Any]) -> int:
    """Use the same attempt bound during plan adoption and task start."""
    value = budgets.get("maxTaskAttempts", 1)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 10:
        raise LifecycleError("task-attempt-budget-invalid", "maxTaskAttempts must be an integer from 1 through 10")
    return value


def _task_attempt(task: dict[str, Any]) -> int:
    value = task.get("attempt", 0)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise LifecycleError("task-attempt-history-invalid", "task attempt number is invalid")
    return value
