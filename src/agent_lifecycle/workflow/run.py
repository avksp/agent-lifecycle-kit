"""Active workflow run projection.

This module is intentionally read-only. It checks the frozen plan and durable
workflow state, then returns the next host action as a typed receipt. Host
adapters remain responsible for launching model/tool work.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object
from agent_lifecycle.contracts.ownership_paths import require_manifest_authority_paths
from agent_lifecycle.freeze import verify_plan_package_integrity
from agent_lifecycle.host_protocol.lifecycle_gate import (
    evaluate_pre_action_gate,
    lifecycle_control_selection,
)
from agent_lifecycle.planning.completeness import require_plan_completeness_pass, validate_plan_completeness
from agent_lifecycle.planning.manifest_contract import remediation_policy_summary
from agent_lifecycle.planning.validation import validate_plan_manifest
from agent_lifecycle.workflow.artifacts import package_root
from agent_lifecycle.workflow.implementation_audit_gate import implementation_audit_blockers
from agent_lifecycle.workflow.next_action import MODEL_CALLS_STARTED, build_managed_next_action
from agent_lifecycle.workflow.state import load_state, state_identity
from agent_lifecycle.workflow.transition_contract import NON_MODEL_ACTION_TYPES


def run_workflow_step(
    *,
    state_path: Path,
    manifest_path: Path,
    operation_id: str,
    expected_revision: int,
    source_revision: str,
    lock_path: Path | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    repository_root: Path | None = None
    blockers: list[dict[str, Any]] = []
    manifest: dict[str, Any] | None = None
    lock: dict[str, Any] | None = None
    package_integrity: dict[str, Any] | None = None
    state: dict[str, Any] | None = None
    next_action: dict[str, Any] | None = None
    control_gate: dict[str, Any] | None = None

    try:
        state = load_state(state_path)
        repository_root = package_root(state_path, state)
        manifest = read_json_object(manifest_path, label="frozen plan manifest")
        validate_plan_manifest(manifest)
        _require_frozen_manifest(manifest)
        require_manifest_authority_paths(manifest, operation_root=repository_root)
        if isinstance(manifest.get("packageIntegrity"), dict):
            require_plan_completeness_pass(validate_plan_completeness(manifest))
        lock = _load_lock(manifest_path, lock_path)
        package_integrity = verify_plan_package_integrity(manifest, lock, repository_root=repository_root)
    except LifecycleError as exc:
        blockers.append(_blocker(exc.code, exc.message, exc.details))

    try:
        if state is None:
            raise LifecycleError("workflow-state-unavailable", "workflow state could not be loaded")
        _require_state_lineage(
            state,
            manifest=manifest,
            expected_revision=expected_revision,
            source_revision=source_revision,
        )
        if not blockers:
            if manifest is None or lock is None or repository_root is None:
                raise LifecycleError("lifecycle-control-context-missing", "frozen plan context is unavailable")
            next_action = build_managed_next_action(state)
            control_gate = _managed_control_gate(
                manifest=manifest,
                lock=lock,
                state=state,
                next_action=next_action,
                package_integrity=package_integrity,
                expected_revision=expected_revision,
                repository_root=repository_root,
            )
            if control_gate.get("blocking") is True and control_gate.get("status") != "PASS":
                blockers.append(
                    {
                        "code": "lifecycle-gate-blocked",
                        "message": "selected lifecycle control blocked the next host action",
                        "context": {"gate": control_gate},
                    }
                )
                next_action = None
            audit_blockers = implementation_audit_blockers(state_path, state)
            if audit_blockers:
                blockers.extend(audit_blockers)
                next_action = None
    except LifecycleError as exc:
        blockers.append(_blocker(exc.code, exc.message, exc.details))

    status = "FAIL" if blockers else "PASS"
    body = {
        "schemaVersion": "agent-workflow-run-receipt.v1",
        "status": status,
        "operationId": operation_id,
        "reason": reason,
        "expectedRevision": expected_revision,
        "sourceRevision": source_revision,
        "state": _state_summary(state_path, state),
        "plan": _plan_summary(manifest, manifest_path),
        "nextAction": next_action or _blocked_next_action(blockers),
        "lifecycleControl": control_gate or _control_off_projection(state),
        "blockers": blockers,
        "modelCallsStarted": MODEL_CALLS_STARTED,
        "stateWritten": False,
        "hostLaunchStarted": False,
        "productionPromotionClaimed": False,
    }
    return {**body, "receiptDigest": canonical_digest(body)}


def _managed_control_gate(
    *,
    manifest: dict[str, Any],
    lock: dict[str, Any] | None,
    state: dict[str, Any],
    next_action: dict[str, Any],
    package_integrity: dict[str, Any] | None,
    expected_revision: int,
    repository_root: Path,
) -> dict[str, Any]:
    level, policy, _ = lifecycle_control_selection(state)
    if level == "OFF":
        return _control_off_projection(state)
    if lock is None:
        return {
            "schemaVersion": "agent-lifecycle-control-gate.v1",
            "gateType": "pre-action",
            "status": "BLOCKED",
            "blocking": True,
            "selected": True,
            "enforcementActive": True,
            "blockers": [{"code": "plan-lock-missing"}],
            "productionPromotionClaimed": False,
            "gateDigest": canonical_digest(
                {
                    "schemaVersion": "agent-lifecycle-control-gate.v1",
                    "gateType": "pre-action",
                    "status": "BLOCKED",
                    "blocking": True,
                    "selected": True,
                    "enforcementActive": True,
                    "blockers": [{"code": "plan-lock-missing"}],
                    "productionPromotionClaimed": False,
                }
            ),
        }
    raw_projected = next_action.get("projectedAction")
    projected: dict[str, Any] = raw_projected if isinstance(raw_projected, dict) else {}
    action_type = projected.get("type")
    raw_task_ids = projected.get("taskIds")
    task_ids = [item for item in raw_task_ids if isinstance(item, str)] if isinstance(raw_task_ids, list) else []
    paths = sorted(
        {
            path
            for task in state.get("tasks", [])
            if task.get("id") in task_ids
            for path in task.get("writes", [])
            if isinstance(path, str)
        }
    )
    if action_type == "finalize-run":
        operation = "run-finalize"
    elif action_type == "launch-tasks":
        operation = "file-edit" if paths else "shell-command"
    elif action_type == "accept-task":
        operation = "task-accept"
    elif action_type in NON_MODEL_ACTION_TYPES:
        return _non_model_control_action_projection(level, action_type, state)
    else:
        return _unsupported_control_action_projection(level, action_type)
    return evaluate_pre_action_gate(
        manifest=manifest,
        lock=lock,
        state=state,
        operation=operation,
        action_digest=str(next_action.get("actionDigest") or canonical_digest(projected)),
        paths=paths,
        requested_level=level,
        policy=policy,
        next_action=next_action,
        task_id=task_ids[0] if task_ids else None,
        expected_state_revision=expected_revision,
        package_integrity=package_integrity,
        repository_root=repository_root,
    )


def _unsupported_control_action_projection(level: str, action_type: Any) -> dict[str, Any]:
    """Report an action without inventing a host operation for it."""

    selected = level in {"OBSERVED", "ENFORCED"}
    blocking = level == "ENFORCED"
    status = "BLOCKED" if blocking else ("REVIEW_REQUIRED" if selected else "PASS")
    body = {
        "schemaVersion": "agent-lifecycle-control-gate.v1",
        "gateType": "pre-action",
        "status": status,
        "blocking": blocking,
        "selected": selected,
        "enforcementActive": blocking,
        "operation": None,
        "actionType": action_type,
        "blockers": [{"code": "control-action-unsupported", "actionType": action_type}],
        "productionPromotionClaimed": False,
    }
    return {**body, "gateDigest": canonical_digest(body)}


def _non_model_control_action_projection(level: str, action_type: Any, state: dict[str, Any]) -> dict[str, Any]:
    """Keep host-owned recovery decisions outside model/file-edit enforcement."""

    body = {
        "schemaVersion": "agent-lifecycle-control-gate.v1",
        "gateType": "pre-action",
        "status": "PASS",
        "blocking": False,
        "selected": level in {"OBSERVED", "ENFORCED"},
        "enforcementActive": False,
        "operation": None,
        "actionType": action_type,
        "stateRevision": state.get("stateRevision"),
        "blockers": [],
        "productionPromotionClaimed": False,
    }
    return {**body, "gateDigest": canonical_digest(body)}


def _control_off_projection(state: dict[str, Any] | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schemaVersion": "agent-lifecycle-control-gate.v1",
        "gateType": "pre-action",
        "status": "PASS",
        "blocking": False,
        "selected": False,
        "enforcementActive": False,
        "level": "OFF",
        "stateRevision": state.get("stateRevision") if isinstance(state, dict) else None,
        "blockers": [],
        "productionPromotionClaimed": False,
    }
    return {**body, "gateDigest": canonical_digest(body)}


def _load_lock(manifest_path: Path, lock_path: Path | None) -> dict[str, Any]:
    path = lock_path or manifest_path.with_name("plan.lock.json")
    return read_json_object(path, label="plan lock")


def _require_frozen_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("status") != "FROZEN":
        raise LifecycleError("plan-not-frozen", "managed lifecycle run requires a FROZEN plan")
    revision = manifest.get("planRevision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise LifecycleError("invalid-plan-manifest", "planRevision must be a positive integer")


def _require_state_lineage(
    state: dict[str, Any],
    *,
    manifest: dict[str, Any] | None,
    expected_revision: int,
    source_revision: str,
) -> None:
    if state["stateRevision"] != expected_revision:
        raise LifecycleError(
            "state-revision-mismatch",
            "workflow state revision mismatch",
            {"expected": expected_revision, "actual": state["stateRevision"]},
        )
    if state.get("sourceRevision") != source_revision:
        raise LifecycleError("source-revision-mismatch", "source revision mismatch")
    if manifest is None:
        return
    package = manifest.get("package", {}) if isinstance(manifest.get("package"), dict) else {}
    package_id = package.get("id")
    if isinstance(package_id, str) and state.get("packageId") != package_id:
        raise LifecycleError("package-id-mismatch", "workflow state packageId does not match manifest")
    if state.get("planRevision") != manifest.get("planRevision"):
        raise LifecycleError("plan-revision-mismatch", "workflow state planRevision does not match manifest")
    digest = canonical_digest(manifest)
    if state.get("planDigest") != digest:
        raise LifecycleError("plan-digest-mismatch", "workflow state planDigest does not match manifest")


def _state_summary(state_path: Path, state: dict[str, Any] | None) -> dict[str, Any] | None:
    if state is None:
        return None
    return {
        **state_identity(state_path, state),
        "runId": state.get("runId"),
        "packageId": state.get("packageId"),
        "planRevision": state.get("planRevision"),
        "planDigest": state.get("planDigest"),
        "phase": state.get("phase"),
    }


def _plan_summary(manifest: dict[str, Any] | None, manifest_path: Path) -> dict[str, Any] | None:
    if manifest is None:
        return None
    package = manifest.get("package", {}) if isinstance(manifest.get("package"), dict) else {}
    return {
        "path": manifest_path.as_posix(),
        "remediationPolicy": remediation_policy_summary(manifest),
        "packageId": package.get("id"),
        "planRevision": manifest.get("planRevision"),
        "planDigest": canonical_digest(manifest),
        "status": manifest.get("status"),
    }


def _blocked_next_action(blockers: list[dict[str, Any]]) -> dict[str, Any]:
    action = {
        "schemaVersion": "agent-workflow-next-action.v1",
        "type": "blocked",
        "status": "BLOCKED",
        "hostActionRequired": False,
        "modelCallsStarted": MODEL_CALLS_STARTED,
        "stateMutationRequired": False,
        "projectedAction": None,
        "taskIds": [],
        "blockers": blockers,
    }
    return {**action, "actionDigest": canonical_digest(action)}


def _blocker(code: str, message: str, context: dict[str, Any] | None = None) -> dict[str, Any]:
    blocker: dict[str, Any] = {"code": code, "message": message}
    if context:
        blocker["context"] = context
    return blocker
