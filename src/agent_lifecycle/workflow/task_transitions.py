"""Task-level workflow transitions."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from typing import cast as _validated_cast

from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object
from agent_lifecycle.contracts.authority_io import AuthorityAppendInput
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, load_json_object
from agent_lifecycle.contracts.operator_signature_schemas import require_operator_authority
from agent_lifecycle.contracts.paths import normalize_repo_path, read_stable_repository_file
from agent_lifecycle.contracts.reviewer_identity_schemas import REVIEWER_REQUIRED_STATE
from agent_lifecycle.contracts.workflow_authorization_schemas import (
    RECEIPTED_AUTHORIZATION_STATES,
    require_open_retained_result_deadlines,
)
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7, has_current_workflow_semantics
from agent_lifecycle.contracts.workflow_storage_schemas import uses_reference_storage
from agent_lifecycle.freeze import verify_plan_lock_envelope
from agent_lifecycle.host_protocol.lifecycle_gate import (
    evaluate_post_action_gate,
    lifecycle_control_selection,
    lifecycle_control_selection_blockers,
    require_lifecycle_gate_pass,
)
from agent_lifecycle.quality.security_analysis import security_analysis_acceptance_blocker
from agent_lifecycle.workflow.artifacts import (
    artifact_identity,
    artifact_path,
    package_root,
    require_artifact_identity,
    validate_attempt_history,
)
from agent_lifecycle.workflow.attempt_budget_limits import require_file_budget_route
from agent_lifecycle.workflow.authority_ownership import verified_authority_paths
from agent_lifecycle.workflow.authorization import read_registration_inputs, verify_retained_result_registration
from agent_lifecycle.workflow.gates import record_gate_receipts, validate_controller_gates
from agent_lifecycle.workflow.implementation_audit_gate import (
    task_implementation_audit_required,
    validate_task_implementation_audit_artifact,
    validate_task_implementation_audit_for_rework,
)
from agent_lifecycle.workflow.model_usage import (
    _attempt_route,
    model_usage_receipt_required,
    token_overrun_warning,
    validate_task_model_usage_receipt,
)
from agent_lifecycle.workflow.operation_kernel import commit_state, load_for_update
from agent_lifecycle.workflow.plan_ownership import validate_task_write_scope as _validate_task_write_scope
from agent_lifecycle.workflow.query import status
from agent_lifecycle.workflow.reviews import (
    _read_committed_result,
    open_finding_ids,
    task_result_freshness_required,
    validate_task_result,
    validate_task_review,
    validate_task_rework_review,
)
from agent_lifecycle.workflow.risk_execution_gate import _evaluate_attempt_risk_usage, validate_attempt_risk_usage
from agent_lifecycle.workflow.selectors import find_task, ready_tasks, unlock_ready_tasks
from agent_lifecycle.workflow.source_worktree import hold_product_root
from agent_lifecycle.workflow.state import (
    GIT_META_PINS_FIELD,
    deadline_after,
    now_iso,
    require_git_meta_pins,
    validate_typed_blocker,
)
from agent_lifecycle.workflow.task_start import (
    _apply_attempt_wall_cap,
    _current_plan_envelope,
    clear_active_attempt_references,
    require_source_and_authorization,
)
from agent_lifecycle.workflow.task_start import (
    start_task as start_task,
)
from agent_lifecycle.workflow.transactions import workflow_transaction

# Compatibility export for the existing finalization boundary.
_clear_active_attempt_references = clear_active_attempt_references

MAX_REMEDIATION_FINDINGS = 128
MAX_REMEDIATION_FINDING_ID_LENGTH = 256


@workflow_transaction
def commit_task_result(
    state_path: Path,
    *,
    task_id: str,
    operation_id: str,
    expected_revision: int,
    source_revision: str,
    result_path: str,
    model_usage_receipt_path: str | None = None,
    budget_targets_path: str | None = None,
    reason: str,
) -> dict[str, Any]:
    state = load_for_update(state_path, operation_id=operation_id, expected_revision=expected_revision)
    payload, _, journal = _prepare_task_result(
        state_path,
        state,
        task_id=task_id,
        operation_id=operation_id,
        source_revision=source_revision,
        result_path=result_path,
        model_usage_receipt_path=model_usage_receipt_path,
        budget_targets_path=budget_targets_path,
        reason=reason,
    )
    commit_state(
        state_path,
        state,
        operation_id=operation_id,
        event_type="task-result-committed",
        payload=payload,
        expected_journal=journal,
    )
    return status(state_path)


@workflow_transaction
def register_retained_result(
    state_path: Path,
    *,
    task_id: str,
    operation_id: str,
    expected_revision: int,
    source_revision: str,
    result_path: str,
    registration_receipt_path: str,
    model_usage_receipt_path: str | None = None,
    budget_targets_path: str | None = None,
    reason: str,
) -> dict[str, Any]:
    """Commit one signed result for an active attempt under an expired execution grant."""
    state = load_for_update(
        state_path, operation_id=operation_id, expected_revision=expected_revision, authorization_required=False
    )
    if (
        state.get("schemaVersion") not in RECEIPTED_AUTHORIZATION_STATES
        or state.get("phase") != "RUNNING"
        or state.get("startMode") != "approval-required"
        or state.get("blocker") is not None
        or state.get("closingWindow") is not None
        or any(task.get("status") == "BLOCKED" for task in state["tasks"])
    ):
        raise LifecycleError("invalid-phase", "Registration requires an unblocked, approval-required RUNNING workflow")
    task = find_task(state, task_id)
    if task.get("status") != "RUNNING" or task.get("result") is not None or not task.get("attempt"):
        raise LifecycleError(
            "invalid-task-status", "Registration requires a running attempt without a committed result"
        )
    require_open_retained_result_deadlines(state, task, now=datetime.now(UTC))
    if GIT_META_PINS_FIELD not in task:
        raise LifecycleError("git-meta-pins-unavailable", "Registration requires Git metadata pinned at task start")

    inputs: dict[str, Any] = {
        "task_id": task_id,
        "operation_id": operation_id,
        "source_revision": source_revision,
        "result_path": result_path,
        "model_usage_receipt_path": model_usage_receipt_path,
        "budget_targets_path": budget_targets_path,
        "reason": reason,
        "retained": True,
    }
    registration_inputs = read_registration_inputs(state_path, state, registration_receipt_path)
    proposed = deepcopy(state)
    payload, evidence, journal = _prepare_task_result(state_path, proposed, **inputs)
    bindings = {
        "operationId": operation_id,
        "taskId": task_id,
        "attempt": task["attempt"],
        "result": payload["result"],
        "reason": reason,
        "changeSetDigest": evidence["changeSetDigest"],
        "evidenceDigest": canonical_digest(evidence),
    }
    registration, recheck_authorization = verify_retained_result_registration(
        state_path, state, task, inputs=registration_inputs, bindings=bindings
    )
    rechecked = deepcopy(state)
    checked_payload, checked_evidence, _ = _prepare_task_result(state_path, rechecked, **inputs)
    if checked_payload != payload or checked_evidence != evidence or proposed != rechecked:
        raise LifecycleError("retained-result-evidence-changed", "Prepared result or required evidence changed")
    root = package_root(state_path, state)
    for identity in (payload["result"], payload["modelUsageReceipt"], *evidence["controllerGateReceipts"]):
        if identity is not None:
            require_artifact_identity(root, identity, label="prepared task result evidence")
    budget = evidence["budgetTargets"]
    if budget is not None:
        raw = read_stable_repository_file(root, budget["path"], max_bytes=MAX_JSON_INPUT_BYTES)
        if hashlib.sha256(raw).hexdigest() != budget["sha256"]:
            raise LifecycleError("retained-result-evidence-changed", "Budget targets changed")
    recheck_authorization()
    commit_state(
        state_path,
        proposed,
        operation_id=operation_id,
        event_type="task-result-committed",
        expected_journal=journal,
        payload={**payload, "retainedResultRegistration": {**registration, "evidence": evidence}},
    )
    return status(state_path)


def _require_original_wall_caps(
    state: dict[str, Any], task: dict[str, Any], manifest: dict[str, Any], events: list[dict[str, Any]]
) -> None:
    budgets = state.get("budgets", {})
    frozen = manifest.get("orchestration", {})
    capped = dict(task)
    starts = [
        event
        for event in events
        if (event.get("runId"), event.get("packageId")) == (state["runId"], state["packageId"])
    ]
    try:
        run_start, attempt_start = (
            datetime.fromisoformat(value) for value in (state["runStartedAt"], task["attemptStartedAt"])
        )
        runs = [
            datetime.fromisoformat(event["recordedAt"]) for event in starts if event["eventType"] == "execution-started"
        ]
        task_event = next(
            event
            for event in starts
            if event["eventType"] == "task-started"
            and event["payload"]["taskId"] == task["id"]
            and event["payload"]["attempt"] == task["attempt"]
        )
        task_recorded = datetime.fromisoformat(task_event["recordedAt"])
        if not run_start <= min(runs) <= max(runs) <= attempt_start <= task_recorded <= datetime.now(UTC):
            raise ValueError
        limits = {
            key: min(int(budgets.get(key, default)), int(frozen.get(key, default)))
            for key, default in (("maxRunWallSeconds", 86400), ("maxTaskWallSeconds", 3600))
        }
        run_limit = deadline_after(state["runStartedAt"], limits["maxRunWallSeconds"])
        capped["attemptDeadlineAt"] = deadline_after(task["attemptStartedAt"], limits["maxTaskWallSeconds"])
        _apply_attempt_wall_cap({"budgets": limits}, capped)
        if any(
            datetime.fromisoformat(deadline) > datetime.fromisoformat(limit)
            for deadline, limit in (
                (state["runDeadlineAt"], run_limit),
                (task["attemptDeadlineAt"], capped["attemptDeadlineAt"]),
            )
        ):
            raise ValueError
    except (AttributeError, KeyError, OverflowError, StopIteration, TypeError, ValueError):
        raise LifecycleError(
            "retained-result-deadline-unavailable", "Registration requires original wall limits"
        ) from None


def _result_usage(
    state: dict[str, Any],
    task: dict[str, Any],
    receipt: dict[str, Any],
    budget_targets: dict[str, Any] | None,
    root: Path,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Keep conformance separate from committing completed work. Never authorize more work."""
    current = (
        state["schemaVersion"] == WORKFLOW_STATE_V7
        and receipt.get("schemaVersion") == "agent-lifecycle-model-usage-receipt.v1"
    )
    validation = validate_task_model_usage_receipt(
        state, task, receipt, budget_targets=budget_targets, repository_root=root, fail_on_invalid=not current
    )
    if not current:
        return validation, validate_attempt_risk_usage(task, receipt, limited_validation=validation)
    if budget_targets is not None:
        tier = (_attempt_route(task) or {}).get("sddTier")
        if receipt.get("sddTier", tier) != tier:
            raise LifecycleError("model-usage-lineage-mismatch", "receipt tier differs from the attempt route")
    if validation["status"] == "FAIL":
        warning = token_overrun_warning(validation["checks"])
        if not warning:
            raise LifecycleError(
                "model-usage-validation-failed", "model usage receipt validation failed", {"validation": validation}
            )
        validation.setdefault("warnings", []).append(warning)
    return validation, _evaluate_attempt_risk_usage(task, receipt, limited_validation=validation)


def _model_validation_summary(validation: dict[str, Any]) -> dict[str, Any]:
    summary = {
        "status": validation["status"],
        "receiptDigest": validation["receiptDigest"],
        "routeDecisionDigest": validation.get("routeDecisionDigest"),
    }
    if validation["status"] == "FAIL":
        summary["checks"] = validation["checks"]
    if validation.get("warnings"):
        summary["warnings"] = validation["warnings"]
    return summary


def _check_submission_scope(
    state_path: Path,
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    result: dict[str, Any],
    freshness: dict[str, Any] | None,
) -> None:
    _validate_task_write_scope(
        state,
        task,
        result,
        changed_files=freshness["allChangedFiles"] if freshness is not None else result.get("changedFiles", []),
        include_plan_scope=freshness is not None,
        repository_root=root,
        protected_only=True,
        state_path=state_path if freshness is not None else None,
    )


def _prepare_task_result(
    state_path: Path,
    state: dict[str, Any],
    *,
    task_id: str,
    operation_id: str,
    source_revision: str,
    result_path: str,
    model_usage_receipt_path: str | None,
    budget_targets_path: str | None,
    reason: str,
    retained: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], AuthorityAppendInput | None]:
    if state["phase"] != "RUNNING":
        raise LifecycleError("invalid-phase", "task result requires RUNNING phase")
    if state.get("sourceRevision") != source_revision:
        raise LifecycleError("source-revision-mismatch", "source revision mismatch")
    task = find_task(state, task_id)
    if task.get("status") != "RUNNING":
        raise LifecycleError("invalid-task-status", f"task {task_id} is not RUNNING")
    require_file_budget_route(state, task)
    validate_attempt_history(state_path, state, task)
    journal = _require_current_a5_admission(state_path, state, task, operation_id, retained=retained)
    gate_receipts = validate_controller_gates(
        state_path,
        state,
        task,
        phase="post-attempt",
        operation_id=operation_id,
        attempt=int(task["attempt"]),
    )
    expected_path = artifact_path(task, "result", int(task["attempt"]))
    if normalize_repo_path(result_path) != expected_path:
        raise LifecycleError("artifact-path-mismatch", "task result path does not match frozen template")
    root = package_root(state_path, state)
    require_git_meta_pins(task, root)
    if "sourceWorktreeBinding" in task:
        verified_authority_paths(root, state_path, state, set(), check_grant=True)
    result = read_json_object(root / expected_path, label="task result")
    identity = artifact_identity(root, expected_path, result)
    freshness = validate_task_result(
        state,
        task,
        result,
        identity,
        repository_root=root,
        require_freshness=retained or task_result_freshness_required(state),
        allow_non_accepting_outcome=has_current_workflow_semantics(state),
    )
    if "sourceWorktreeBinding" not in task and (retained or isinstance(state.get("writePolicy"), dict)):
        _check_submission_scope(state_path, root, state, task, result, freshness)
    control_post_action = _validate_control_post_action(state, task, result, root)
    model_usage_identity = None
    budget_targets_identity = None
    if model_usage_receipt_required(task):
        if model_usage_receipt_path is None:
            raise LifecycleError(
                "model-usage-receipt-required",
                "task result requires a model usage receipt for the attempt model route",
            )
        usage_path = normalize_repo_path(model_usage_receipt_path, label="model usage receipt")
        receipt = read_json_object(root / usage_path, label="model usage receipt")
        model_usage_identity = artifact_identity(root, usage_path, receipt)
        budget_targets: dict[str, Any] | None
        if retained and budget_targets_path is not None:
            budget_path = normalize_repo_path(budget_targets_path, label="budget targets")
            raw = read_stable_repository_file(root, budget_path, max_bytes=MAX_JSON_INPUT_BYTES, label="budget targets")
            budget_targets = load_json_object(raw, label="budget targets")
            budget_targets_identity = {
                "path": budget_path,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
            }
        else:
            budget_targets = _read_budget_targets(root, budget_targets_path)
        validation, risk_validation = _result_usage(state, task, receipt, budget_targets, root)
        task["modelUsageReceipt"] = {
            **model_usage_identity,
            "operationId": receipt["operationId"],
            "host": receipt["host"],
            "modelClass": receipt["modelClass"],
            "usage": dict(receipt["usage"]),
            "validation": _model_validation_summary(validation),
            "riskValidation": risk_validation,
        }
        if "usageAssurance" in validation:
            task["modelUsageReceipt"]["usageAssurance"] = dict(validation["usageAssurance"])
            task["sourceUsageAssurance"] = dict(validation["usageAssurance"])
    elif model_usage_receipt_path is not None:
        raise LifecycleError(
            "unexpected-model-usage-receipt",
            "task attempt does not require a model usage receipt",
        )
    task["result"] = identity
    if freshness is not None:
        task["resultChangeSetEvidence"] = freshness
    if control_post_action is not None:
        task["lifecycleControlPostAction"] = control_post_action
    task["status"] = "VERIFYING"
    task["lastReason"] = reason
    record_gate_receipts(task, gate_receipts)
    if not has_current_workflow_semantics(state):
        state["phase"] = "STEP_REVIEW"
    from agent_lifecycle.workflow.limited_usage import require_task_source_frontier_current

    require_task_source_frontier_current(root, state, task)
    payload = {
        "taskId": task_id,
        "attempt": task["attempt"],
        "result": identity,
        "modelUsageReceipt": model_usage_identity,
        "reason": reason,
    }
    if not retained:
        return payload, {}, journal
    evidence = {
        "changeSetDigest": canonical_digest(result["changeSet"]),
        "controllerGateReceipts": gate_receipts,
        "modelUsageReceipt": model_usage_identity,
        "budgetTargets": budget_targets_identity,
        "lifecycleControlPostActionDigest": control_post_action["gateDigest"] if control_post_action else None,
    }
    return payload, evidence, journal


@workflow_transaction
def accept_task(
    state_path: Path,
    *,
    task_id: str,
    operation_id: str,
    expected_revision: int,
    review_path: str,
    implementation_audit_path: str | None = None,
    reason: str,
) -> dict[str, Any]:
    state = load_for_update(state_path, operation_id=operation_id, expected_revision=expected_revision)
    expected_phase = "RUNNING" if has_current_workflow_semantics(state) else "STEP_REVIEW"
    if state["phase"] != expected_phase:
        raise LifecycleError("invalid-phase", "task acceptance requires STEP_REVIEW phase")
    authorization = state.get("authorization")
    if not isinstance(authorization, dict) or authorization.get("granted") is not True:
        raise LifecycleError("authorization-required", "task acceptance requires execution authorization")
    task = find_task(state, task_id)
    if task.get("status") != "VERIFYING":
        raise LifecycleError("invalid-task-status", f"task {task_id} is not VERIFYING")
    validate_attempt_history(state_path, state, task)
    journal = _require_current_a5_admission(state_path, state, task, operation_id)
    gate_receipts = validate_controller_gates(
        state_path,
        state,
        task,
        phase="pre-acceptance",
        operation_id=operation_id,
        attempt=int(task["attempt"]),
    )
    expected_path = artifact_path(task, "review", int(task["attempt"]))
    if normalize_repo_path(review_path) != expected_path:
        raise LifecycleError("artifact-path-mismatch", "task review path does not match frozen template")
    root = package_root(state_path, state)
    review = read_json_object(root / expected_path, label="task review")
    identity = artifact_identity(root, expected_path, review)
    result = _read_committed_result(root, task)
    admission = validate_task_review(state, task, review, result=result)
    if admission is not None:
        identity["reviewerAdmission"] = admission
    freshness = validate_task_result(
        state,
        task,
        result,
        task["result"],
        repository_root=root,
        snapshot_path=state_path,
        require_freshness=task_result_freshness_required(state),
    )
    ownership_paths = freshness["allChangedFiles"] if freshness is not None else result.get("changedFiles", [])
    verified_evidence: set[str] = set()
    implementation_audit = _validate_implementation_audit(
        state_path,
        state,
        task,
        implementation_audit_path=implementation_audit_path,
        verified_evidence=verified_evidence,
    )
    with hold_product_root(root, state, task) as product_root:
        ownership_receipt = _validate_task_write_scope(
            state,
            task,
            result,
            changed_files=ownership_paths,
            state_path=state_path,
            audit_identity=implementation_audit,
            review_identity=identity,
            verified_evidence=verified_evidence,
            include_plan_scope=freshness is not None,
            repository_root=product_root,
        )
    _require_control_task_acceptance(state, task)
    record_gate_receipts(task, gate_receipts)
    task["ownershipReceipt"] = ownership_receipt
    if implementation_audit is not None:
        task["implementationAuditReport"] = implementation_audit
    from agent_lifecycle.workflow.limited_usage import (
        PreparedSourceRegistry,
        refresh_committed_source_assurance,
        require_task_source_frontier_current,
    )

    prepared_registries: list[PreparedSourceRegistry] = []
    source_assurance = refresh_committed_source_assurance(root, state, task, prepared_registries=prepared_registries)
    if source_assurance is not None:
        task["sourceUsageAssurance"] = source_assurance
    require_task_source_frontier_current(root, state, task)
    _mark_task_accepted(state, task, review, identity, reason)
    commit_state(
        state_path,
        state,
        operation_id=operation_id,
        event_type="task-accepted",
        expected_journal=journal,
        persist_artifacts=tuple(registry.persist for registry in prepared_registries),
        payload={"taskId": task_id, "attempt": task["attempt"], "review": task["review"], "reason": reason},
    )
    return status(state_path)


@workflow_transaction
def rework_task(
    state_path: Path,
    *,
    task_id: str,
    operation_id: str,
    expected_revision: int,
    source_revision: str,
    review_path: str,
    finding_ids: list[str],
    implementation_audit_path: str | None = None,
    reason: str,
    record_rework_only: bool = False,
) -> dict[str, Any]:
    """Apply rework, or explicitly retain its evidence pending a plan decision."""

    state = load_for_update(state_path, operation_id=operation_id, expected_revision=expected_revision)
    expected_phase = "RUNNING" if has_current_workflow_semantics(state) else "STEP_REVIEW"
    if state.get("phase") != expected_phase:
        raise LifecycleError("invalid-phase", "task rework requires STEP_REVIEW phase")
    require_source_and_authorization(state, source_revision)
    task = find_task(state, task_id)
    if task.get("status") != "VERIFYING":
        raise LifecycleError("invalid-task-status", f"task {task_id} is not VERIFYING")
    hold = _rework_disposition(state, task, record_rework_only)
    if hold or not has_current_workflow_semantics(state):
        _require_no_active_sibling(state, task_id)
    review_identity, audit_identity, requested = _rework_evidence(
        state_path, state, task, review_path, implementation_audit_path, finding_ids, record_rework_only
    )
    if hold:
        blocker = validate_typed_blocker(
            {
                "scope": "task",
                "recoveryRoute": "replan-task",
                "code": "task-rework-recorded",
                "reason": reason,
                "cause": hold,
                "taskId": task_id,
                "attempt": task["attempt"],
                "review": review_identity,
                "implementationAuditReport": audit_identity,
                "findingIds": requested,
                "result": dict(task["result"]),
            }
        )
        task["blocker"] = state["blocker"] = blocker
        state["phase"] = "BLOCKED"
        commit_state(
            state_path,
            state,
            operation_id=operation_id,
            event_type="run-blocked",
            payload={"previousPhase": expected_phase, "blocker": blocker},
        )
        return status(state_path)
    root = package_root(state_path, state)
    from agent_lifecycle.workflow.source_worktree import archive_attempt_source

    source_event, expected_journal = archive_attempt_source(root, state, task)
    _validated_cast(list[dict[str, Any]], task.setdefault("attemptHistory", [])).append(
        {
            "schemaVersion": "agent-task-attempt-history-entry.v1",
            "runId": state.get("runId"),
            "packageId": state.get("packageId"),
            "taskId": task.get("id"),
            "attempt": task["attempt"],
            "planRevision": state.get("planRevision"),
            "planDigest": state.get("planDigest"),
            "sourceRevision": state.get("sourceRevision"),
            "result": dict(task["result"]),
            "review": review_identity,
            "implementationAuditReport": audit_identity,
            "findingIds": requested,
            "archivedAt": now_iso(),
            **{
                key: deepcopy(task[key])
                for key in (
                    "attemptStartedAt",
                    "attemptDeadlineAt",
                    "usageIterations",
                    "usageTotals",
                    "sourceWorktreeBinding",
                )
                if key in task
            },
        }
    )
    if uses_reference_storage(state) and "resultChangeSetEvidence" in task:
        task["attemptHistory"][-1]["resultChangeSetEvidence"] = task["resultChangeSetEvidence"]
    task["remediationFindingIds"] = requested
    clear_active_attempt_references(task)
    task.pop("sourceWorktreeBinding", None)
    task["status"] = "REWORK"
    task["lastReason"] = reason
    if not has_current_workflow_semantics(state):
        state["phase"] = "REMEDIATING"
    commit_state(
        state_path,
        state,
        operation_id=operation_id,
        event_type="task-rework-requested",
        expected_journal=expected_journal,
        payload={
            **source_event,
            "taskId": task_id,
            "attempt": task["attempt"],
            "findingIds": requested,
            "review": review_identity,
            "implementationAuditReport": audit_identity,
            "reason": reason,
        },
    )
    return status(state_path)


def _validate_implementation_audit(
    state_path: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    implementation_audit_path: str | None,
    verified_evidence: set[str],
) -> dict[str, Any] | None:
    if implementation_audit_path is None:
        if task_implementation_audit_required(state_path, state, task):
            code = security_analysis_acceptance_blocker(task)
            raise LifecycleError(
                code,
                "task acceptance requires an accepted implementation audit report",
                {"taskId": task.get("id")},
            )
        return None
    return validate_task_implementation_audit_artifact(
        state_path, state, task, implementation_audit_path, verified_evidence=verified_evidence
    )


def _require_current_a5_admission(
    state_path: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    operation_id: str,
    *,
    retained: bool = False,
) -> AuthorityAppendInput | None:
    from agent_lifecycle.workflow._review_journal import hold_review_journal
    from agent_lifecycle.workflow.events import event_log_path, read_events
    from agent_lifecycle.workflow.immutable_input import (
        is_unadopted_ordinary_context,
        original_admission_from_events,
        require_task_consumer_admission,
    )

    if is_unadopted_ordinary_context(state, task):
        if retained:
            raise LifecycleError("a5-context-invalid", "Registration requires an adopted frozen plan")
        return None
    root = package_root(state_path, state)
    manifest, lock, verification = _current_plan_envelope(root, state)
    if verification.get("manifestHash") != state["planDigest"] or lock.get("manifestHash") != state["planDigest"]:
        raise LifecycleError("a5-context-invalid", "A5 consumer plan identity is not verified")
    path = event_log_path(state_path, state)
    journal = None
    if "sourceWorktreeBinding" in task:
        with hold_review_journal(root, path, state) as (records, journal):
            events = list(records.values())
    else:
        events = list(read_events(path))
    if retained:
        events = _retained_registration_events(root, state, manifest, verification, events, operation_id)
    registry = (
        read_json_object(root / "profiles/immutable-input-adapter-capabilities.v1.json", label="A5 route boundaries")
        if "immutableInput" in manifest
        else None
    )
    require_task_consumer_admission(
        manifest,
        state,
        task,
        {
            "runId": state["runId"],
            "packageId": state["packageId"],
            "taskId": task["id"],
            "targetAttempt": task["attempt"],
            "operationId": operation_id,
            "stateRevision": state["stateRevision"],
            "planDigest": state["planDigest"],
            "sourceRevision": state["sourceRevision"],
        },
        registry=registry,
        trusted_original_admission=original_admission_from_events(state, task, events, require_legacy_start=retained),
    )
    if retained:
        _require_original_wall_caps(state, task, manifest, events)
    return journal


def _retained_registration_events(
    root: Path,
    state: dict[str, Any],
    manifest: dict[str, Any],
    verification: dict[str, Any],
    events: list[dict[str, Any]],
    operation_id: str,
) -> list[dict[str, Any]]:
    if any(event.get("operationId") == operation_id for event in events):
        raise LifecycleError("duplicate-operation", "Operation already recorded in the workflow journal")
    base = manifest.get("baseRevision")
    if (
        verification["planRevision"] != state["planRevision"]
        or manifest["package"].get("id") != state["packageId"]
        or not isinstance(base, dict)
        or base.get("sha") != state["sourceRevision"]
    ):
        raise LifecycleError("plan-lock-mismatch", "Frozen plan lineage differs from workflow state")
    if require_operator_authority(manifest) != require_operator_authority(state, state=True):
        raise LifecycleError("operator-signature-invalid", "Registration signing policy differs from the frozen plan")
    lock_path = f"{manifest['package']['planArtifactRoot'].rstrip('/')}/plan.lock.json"
    raw = read_stable_repository_file(root, lock_path, max_bytes=MAX_JSON_INPUT_BYTES, label="frozen plan lock")
    packet_set = state.get("packetSet")
    if not isinstance(packet_set, dict) or hashlib.sha256(raw).hexdigest() != packet_set.get("planLockSha256"):
        raise LifecycleError("plan-lock-mismatch", "Registration requires the adopted plan lock bytes")
    return [
        event
        for event in events
        if event.get("eventType") != "task-started"
        or (
            isinstance(event.get("payload"), dict)
            and event["payload"].get("planDigest") == state["planDigest"]
            and event["payload"].get("sourceRevision") == state["sourceRevision"]
        )
    ]


def _read_budget_targets(root: Path, budget_targets_path: str | None) -> dict[str, Any] | None:
    if budget_targets_path is None:
        return None
    return read_json_object(
        root / normalize_repo_path(budget_targets_path, label="budget targets"),
        label="budget targets",
    )


def _mark_task_accepted(
    state: dict[str, Any],
    task: dict[str, Any],
    review: dict[str, Any],
    identity: dict[str, Any],
    reason: str,
) -> None:
    task["review"] = {
        **identity,
        "reviewId": review["reviewId"],
        "reviewer": review["reviewer"]["id"],
        "reviewerRunId": review["reviewer"]["runId"],
        "surface": review["reviewer"]["surface"],
        "verdict": review["verdict"],
    }
    task["status"] = "ACCEPTED"
    task["lastReason"] = reason
    task.pop("attemptStartedAt", None)
    task.pop("attemptDeadlineAt", None)
    task.pop("attemptModelRoute", None)
    task["remediationFindingIds"] = []
    unlock_ready_tasks(state)
    if has_current_workflow_semantics(state):
        required = [item for item in state.get("tasks", []) if item.get("required", True)]
        active = any(item.get("status") in {"RUNNING", "VERIFYING"} for item in state.get("tasks", []))
        complete = bool(required) and all(item.get("status") == "ACCEPTED" for item in required)
        state["phase"] = "FINAL_AUDIT" if complete and not active else "RUNNING"
    else:
        state["phase"] = "RUNNING" if ready_tasks(state) else "FINAL_AUDIT"


def _rework_evidence(
    state_path: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    review_path: str,
    implementation_audit_path: str | None,
    finding_ids: list[str],
    record_only: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    task_id = task["id"]
    validate_attempt_history(state_path, state, task)
    root = package_root(state_path, state)
    result = _read_committed_result(root, task)
    validate_task_result(
        state,
        task,
        result,
        task["result"],
        repository_root=root,
        require_freshness=task_result_freshness_required(state),
        allow_non_accepting_outcome=has_current_workflow_semantics(state),
    )
    expected_review_path = artifact_path(task, "review", int(task["attempt"]))
    if normalize_repo_path(review_path) != expected_review_path:
        raise LifecycleError("artifact-path-mismatch", "task review path does not match frozen template")
    review = read_json_object(root / expected_review_path, label="task review")
    review_identity = artifact_identity(root, expected_review_path, review)
    validate_task_rework_review(state, task, review, result=result)
    required_audit = task_implementation_audit_required(state_path, state, task)
    audit_identity: dict[str, Any] | None = None
    audit: dict[str, Any] | None = None
    if implementation_audit_path is not None:
        audit_identity, audit = validate_task_implementation_audit_for_rework(
            state_path,
            state,
            task,
            implementation_audit_path,
        )
    elif required_audit:
        raise LifecycleError(
            "implementation-audit-required",
            "task rework requires the configured implementation audit report",
            {"taskId": task_id},
        )
    if review.get("verdict") != "REWORK" and (audit is None or audit.get("verdict") != "REWORK"):
        raise LifecycleError(
            "task-rework-verdict-required",
            "review or implementation audit must have a REWORK verdict",
        )
    available = set()
    if review.get("verdict") == "REWORK":
        available.update(open_finding_ids(review))
    if audit is not None and (record_only or audit.get("verdict") in {"REWORK", "BLOCKED"}):
        available.update(open_finding_ids(audit))
    requested = _normalize_finding_ids(sorted(available) if record_only and not finding_ids else finding_ids)
    missing = sorted(set(requested).difference(available))
    omitted = sorted(available.difference(requested))
    if missing or omitted:
        raise LifecycleError(
            "task-rework-finding-mismatch",
            "finding IDs must exactly match the open findings in the REWORK evidence",
            {"missing": missing, "omitted": omitted, "available": sorted(available)},
        )
    return review_identity, audit_identity, requested


def _rework_disposition(state: dict[str, Any], task: dict[str, Any], record_only: bool) -> str | None:
    if record_only and (
        not has_current_workflow_semantics(state) or state.get("schemaVersion") == REVIEWER_REQUIRED_STATE
    ):
        raise LifecycleError("task-rework-record-unsupported", "Recording requires a workflow that can adopt a plan")
    budgets = state.get("budgets", {}) if isinstance(state.get("budgets"), dict) else {}
    mode = budgets.get("remediationMode", "off")
    max_attempts = budgets.get("maxTaskAttempts", 1)
    if record_only and mode == "off":
        return "task-remediation-disabled"
    if mode not in {"ask", "bounded-auto"}:
        raise LifecycleError("task-remediation-disabled", "the frozen plan does not enable task remediation")
    if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or not 2 <= max_attempts <= 10:
        raise LifecycleError("task-attempt-budget-invalid", "enabled remediation requires 2-10 task attempts")
    attempt = task.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise LifecycleError("task-attempt-history-invalid", "task attempt number is invalid")
    if attempt >= max_attempts:
        if record_only:
            return "task-attempt-budget-exhausted"
        raise LifecycleError(
            "task-attempt-budget-exhausted",
            "task has no remaining remediation attempt",
            {"attempt": task.get("attempt"), "maxTaskAttempts": max_attempts},
        )
    if record_only:
        raise LifecycleError("task-remediation-available", "Use the authorized remediation route")
    return None


def _require_no_active_sibling(state: dict[str, Any], task_id: str) -> None:
    active = [
        task.get("id")
        for task in state.get("tasks", [])
        if task.get("id") != task_id
        and task.get("status") in {"RUNNING", "VALIDATING", "VERIFYING", "ACCEPTANCE_PENDING"}
    ]
    if active:
        raise LifecycleError(
            "task-rework-active-sibling",
            "task rework requires all sibling tasks to be inactive",
            {"taskIds": active},
        )


def _normalize_finding_ids(finding_ids: list[str]) -> list[str]:
    if not finding_ids or any(not isinstance(item, str) or not item.strip() for item in finding_ids):
        raise LifecycleError("task-rework-findings-required", "at least one non-empty finding ID is required")
    values = sorted(set(item.strip() for item in finding_ids))
    if len(values) > MAX_REMEDIATION_FINDINGS or any(len(item) > MAX_REMEDIATION_FINDING_ID_LENGTH for item in values):
        raise LifecycleError(
            "task-rework-findings-limit",
            "remediation finding IDs exceed the fixed contract limit",
            {"maxFindings": MAX_REMEDIATION_FINDINGS, "maxIdLength": MAX_REMEDIATION_FINDING_ID_LENGTH},
        )
    return values


def _validate_control_post_action(
    state: dict[str, Any],
    task: dict[str, Any],
    result: dict[str, Any],
    root: Path,
) -> dict[str, Any] | None:
    level, policy, evidence = lifecycle_control_selection(state)
    selection_blockers = lifecycle_control_selection_blockers(state, requested_level=level)
    if selection_blockers:
        raise LifecycleError(
            "lifecycle-control-selection-invalid",
            "selected lifecycle control is not bound to the frozen plan",
            {"blockers": selection_blockers},
        )
    if level not in {"OBSERVED", "ENFORCED"}:
        return None
    manifest_path = state.get("manifestPath")
    if not isinstance(manifest_path, str):
        raise LifecycleError(
            "lifecycle-control-context-missing",
            "selected lifecycle control requires the adopted manifest path",
        )
    manifest = read_json_object(root / normalize_repo_path(manifest_path), label="frozen plan manifest")
    lock_path = Path(manifest_path).with_name("plan.lock.json")
    lock = read_json_object(root / normalize_repo_path(lock_path.as_posix()), label="plan lock")
    verify_plan_lock_envelope(manifest, lock)
    selection_blockers = lifecycle_control_selection_blockers(
        state,
        manifest=manifest,
        requested_level=level,
    )
    if selection_blockers:
        raise LifecycleError(
            "lifecycle-control-selection-invalid",
            "selected lifecycle control is not bound to the frozen plan",
            {"blockers": selection_blockers},
        )
    pre_action = task.get("lifecycleControlPreAction")
    if not isinstance(pre_action, dict):
        pre_action = (
            _validated_cast(dict[str, Any], evidence.get("preAction"))
            if isinstance(evidence.get("preAction"), dict)
            else None
        )
    gate = evaluate_post_action_gate(
        pre_action=pre_action or {},
        repository_root=root,
        manifest=manifest,
        actual_changed_paths=result.get("changedFiles", []),
        outcome={
            "status": "PASS",
            "changed": bool(result.get("changedFiles")),
            "taskId": task.get("id"),
        },
        actual_status="PASS",
        event=_validated_cast(dict[str, Any], evidence.get("postEvent"))
        if isinstance(evidence.get("postEvent"), dict)
        else None,
        policy=policy,
    )
    require_lifecycle_gate_pass(gate, gate_type="post-action")
    return gate


def _require_control_task_acceptance(state: dict[str, Any], task: dict[str, Any]) -> None:
    level, _, evidence = lifecycle_control_selection(state)
    selection_blockers = lifecycle_control_selection_blockers(state, requested_level=level)
    if selection_blockers:
        raise LifecycleError(
            "lifecycle-control-selection-invalid",
            "selected lifecycle control is not bound to the frozen plan",
            {"blockers": selection_blockers},
        )
    if level not in {"OBSERVED", "ENFORCED"}:
        return
    post_action = task.get("lifecycleControlPostAction")
    if not isinstance(post_action, dict):
        post_action = (
            _validated_cast(dict[str, Any], evidence.get("postAction"))
            if isinstance(evidence.get("postAction"), dict)
            else None
        )
    if (
        not isinstance(post_action, dict)
        or post_action.get("status") != "PASS"
        or post_action.get("gateDigest")
        != canonical_digest({key: value for key, value in post_action.items() if key != "gateDigest"})
    ):
        raise LifecycleError(
            "lifecycle-control-evidence-required",
            "selected lifecycle control requires accepted post-action evidence",
            {"taskId": task.get("id"), "level": level},
        )
