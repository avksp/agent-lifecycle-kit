"""Run-level workflow transitions."""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object
from agent_lifecycle.contracts.authority_io import AuthorityAppendInput
from agent_lifecycle.contracts.operator_signature import operator_observed_at, verify_operator_subject
from agent_lifecycle.contracts.operator_signature_schemas import require_operator_authority
from agent_lifecycle.contracts.paths import normalize_repo_path
from agent_lifecycle.contracts.workflow_state_schemas import has_current_workflow_semantics
from agent_lifecycle.workflow._review_journal import hold_review_journal
from agent_lifecycle.workflow.artifacts import artifact_identity, package_root, require_artifact_identity
from agent_lifecycle.workflow.closing_policy import require_native_closing_action
from agent_lifecycle.workflow.events import event_log_path
from agent_lifecycle.workflow.operation_kernel import commit_state, load_for_update
from agent_lifecycle.workflow.query import status
from agent_lifecycle.workflow.reviews import task_result_freshness_required, validate_task_result
from agent_lifecycle.workflow.selectors import find_task
from agent_lifecycle.workflow.state import EXTERNAL_ACTION_PHASES, TERMINAL_PHASES, validate_typed_blocker
from agent_lifecycle.workflow.transactions import workflow_transaction

REVIEW_INTERRUPTION_CODES = {"review-response-missing", "review-response-truncated"}


@workflow_transaction
def cancel_run(
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int,
    reason: str,
    signature_path: str | None = None,
) -> dict[str, Any]:
    """Record an operator stop while preserving execution and accounting history."""
    if not operation_id.strip() or not reason.strip():
        raise LifecycleError("invalid-run-cancellation", "Cancellation requires an operation ID and a reason")
    state = load_for_update(
        state_path, operation_id=operation_id, expected_revision=expected_revision, authorization_required=False
    )
    if state["phase"] in TERMINAL_PHASES:
        raise LifecycleError("terminal-run", "Terminal workflow cannot be cancelled")
    observed_at = operator_observed_at()
    require_native_closing_action(state, "cancel", observed_at)
    subject = {
        "schemaVersion": "agent-workflow-cancellation.v1",
        "stateDigest": canonical_digest(state),
        "reason": reason,
    }
    policy = require_operator_authority(state, state=True)
    if policy is not None and policy["mode"] == "required" and not signature_path:
        raise LifecycleError("operator-signature-missing", "Cancellation requires a verified operator signature")
    payload: dict[str, Any] = {
        "previousPhase": state["phase"],
        "previousBlocker": state.get("blocker"),
        **subject,
    }
    if signature_path is not None:
        receipt = verify_operator_subject(
            state,
            "cancel",
            root=package_root(state_path, state),
            signature_path=signature_path,
            observed_at=observed_at,
            operation_id=operation_id,
            subject=subject,
        )
        if receipt is not None:
            payload["operatorSignature"] = receipt
    state["phase"] = "CANCELLED"
    state["blocker"] = None
    commit_state(state_path, state, operation_id=operation_id, event_type="run-cancelled", payload=payload)
    return status(state_path)


@workflow_transaction
def block_run(
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int,
    blocker_code: str,
    reason: str,
    review_task_id: str | None = None,
) -> dict[str, Any]:
    state = load_for_update(state_path, operation_id=operation_id, expected_revision=expected_revision)
    if state["phase"] in TERMINAL_PHASES:
        raise LifecycleError("terminal-run", "terminal workflow state cannot be blocked")
    if state["phase"] == "BLOCKED":
        raise LifecycleError("nested-blocker-forbidden", "a blocked workflow cannot be blocked again")
    subject = None
    if blocker_code in REVIEW_INTERRUPTION_CODES:
        if not has_current_workflow_semantics(state) or not review_task_id:
            raise LifecycleError(
                "review-interruption-task-required", "technical review interruption requires v4 and a task"
            )
        subject = _technical_review_subject(state_path, state, review_task_id)
    elif review_task_id is not None:
        raise LifecycleError("review-interruption-code-required", "review task requires a technical interruption code")
    previous = state["phase"]
    state["phase"] = "BLOCKED"
    blocker: dict[str, Any] = {"code": blocker_code, "reason": reason, "resumePhase": previous}
    if has_current_workflow_semantics(state):
        blocker.update({"scope": "run", "recoveryRoute": "resolve-run"})
        if subject is not None:
            blocker["reviewSubject"] = subject
        validate_typed_blocker(blocker)
    state["blocker"] = blocker
    commit_state(
        state_path=state_path,
        state=state,
        operation_id=operation_id,
        event_type="run-blocked",
        payload={"previousPhase": previous, "blocker": state["blocker"]},
    )
    return status(state_path)


@workflow_transaction
def resolve_blocker(
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int,
    reason: str,
) -> dict[str, Any]:
    state = load_for_update(state_path, operation_id=operation_id, expected_revision=expected_revision)
    resume_phase, expected_journal, usage_warning = _prepare_resolution(state_path, state)
    previous = state["phase"]
    state["phase"] = resume_phase
    state["blocker"] = None
    commit_state(
        state_path=state_path,
        state=state,
        operation_id=operation_id,
        event_type="run-resolved",
        expected_journal=expected_journal,
        payload={"previousPhase": previous, "resumePhase": resume_phase, "reason": reason},
    )
    result = status(state_path)
    if usage_warning is not None:
        result["usageWarning"] = usage_warning
    return result


def require_resolvable_blocker(state_path: Path, state: dict[str, Any]) -> str:
    """Validate the current blocker and return its resume phase without writes."""
    phase, _, _ = _prepare_resolution(state_path, state)
    return phase


def _prepare_resolution(
    state_path: Path, state: dict[str, Any]
) -> tuple[str, AuthorityAppendInput | None, dict[str, Any] | None]:
    if state["phase"] != "BLOCKED":
        raise LifecycleError("invalid-phase", "only BLOCKED runs can be resolved")
    blocker = state.get("blocker")
    if not isinstance(blocker, dict):
        raise LifecycleError("invalid-workflow-state", "blocked run has no blocker")
    if "scope" in blocker:
        validate_typed_blocker(blocker)
        if blocker.get("scope") != "run" or blocker.get("recoveryRoute") != "resolve-run":
            raise LifecycleError(
                "typed-blocker-route-required",
                "task, plan and external blockers require their named recovery route",
            )
    expected_journal = None
    usage_warning = None
    if blocker.get("code") in REVIEW_INTERRUPTION_CODES:
        missing_token_tasks = _require_review_recovery(state_path, state, blocker)
        if missing_token_tasks:
            usage_warning = {
                "code": "review-token-usage-unavailable",
                "reportedTokens": None,
                "taskIds": missing_token_tasks,
            }
        expected_journal = _review_journal(state_path, state, blocker)
    resume_phase = blocker.get("resumePhase")
    if not isinstance(resume_phase, str) or resume_phase in TERMINAL_PHASES:
        raise LifecycleError("invalid-workflow-state", "blocker resumePhase is invalid")
    return resume_phase, expected_journal, usage_warning


def _review_journal(state_path: Path, state: dict[str, Any], blocker: dict[str, Any]) -> AuthorityAppendInput:
    """Bind technical recovery to the recorded interruption and the journal verified for append."""
    root = package_root(state_path, state)
    path = event_log_path(state_path, state)
    with hold_review_journal(root, path, state) as (events, expected):
        interruption = None
        for revision, event in enumerate(events.values(), start=2):
            if event["stateRevision"] != revision:
                raise LifecycleError("review-recovery-history-mismatch", "Review history is incomplete")
            if event["eventType"] == "run-blocked":
                interruption = event
            elif event["eventType"] == "run-resolved":
                interruption = None
        if (
            interruption is None
            or interruption["payload"].get("previousPhase") != blocker.get("resumePhase")
            or canonical_digest(interruption["payload"].get("blocker")) != canonical_digest(blocker)
        ):
            raise LifecycleError("review-recovery-history-mismatch", "Review interruption differs from the journal")
        task = find_task(state, blocker["reviewSubject"]["taskId"])
        _require_review_lineage(events, state, task, interruption["stateRevision"])
        return expected


def _require_review_lineage(
    events: dict[str, dict[str, Any]], state: dict[str, Any], task: dict[str, Any], interruption: int
) -> None:
    """Check the current plan's attempt within the same held journal, without reopening it."""
    run = start = result = None
    for event in events.values():
        kind, payload = event["eventType"], event["payload"]
        if kind == "plan-adopted":
            run = start = result = None
        elif kind == "execution-started":
            run = event
        elif payload.get("taskId") == task["id"]:
            if kind == "task-started":
                start, result = event, None
            elif kind == "task-result-committed":
                result = event
    if (
        start is None
        or result is None
        or not start["stateRevision"] < result["stateRevision"] < interruption
        or (run is not None and run["stateRevision"] >= start["stateRevision"])
        or start["payload"].get("planDigest") != state["planDigest"]
        or start["payload"].get("sourceRevision") != state["sourceRevision"]
        or any(
            type(e["payload"].get("attempt")) is not int or e["payload"]["attempt"] != task["attempt"]
            for e in (start, result)
        )
        or canonical_digest(result["payload"].get("result")) != canonical_digest(task["result"])
    ):
        raise LifecycleError("review-recovery-history-mismatch", "Review differs from the recorded attempt or result")
    if run is not None:
        _check_start_clocks(run["payload"], "run", state)
    _check_start_clocks(start["payload"], "attempt", task)


def _check_start_clocks(payload: dict[str, Any], scope: str, owner: dict[str, Any]) -> None:
    # Earlier journal entries have no clock observation. They establish no additional authority.
    key = scope + "Clocks"
    if key not in payload:
        return
    pair = {scope + suffix: owner.get(scope + suffix) for suffix in ("StartedAt", "DeadlineAt")}
    if not all(isinstance(value, str) for value in pair.values()) or payload[key] != pair:
        raise LifecycleError("review-recovery-history-mismatch", "Review clocks differ from the recorded start")


def _technical_review_subject(state_path: Path, state: dict[str, Any], task_id: str) -> dict[str, Any]:
    task = find_task(state, task_id)
    if task.get("status") != "VERIFYING" or not isinstance(task.get("result"), dict) or task.get("pendingDecision"):
        raise LifecycleError(
            "review-interruption-subject-invalid", "technical recovery requires a pending implementation review"
        )
    root = package_root(state_path, state)
    result = require_artifact_identity(root, task["result"], label="pending review subject")
    if any(result.get(key) != state.get(key) for key in ("runId", "planDigest", "sourceRevision")):
        raise LifecycleError("review-interruption-subject-invalid", "pending result does not match the current run")
    if "planRevision" in result and result["planRevision"] != state.get("planRevision"):
        raise LifecycleError("review-interruption-subject-invalid", "pending result has another plan revision")
    if result.get("taskId") != task_id or result.get("attempt") != task.get("attempt"):
        raise LifecycleError("review-interruption-subject-invalid", "pending result does not match the current attempt")
    packet = task.get("packet")
    if isinstance(packet, dict) and result.get("taskPacketHash") != packet.get("sha256"):
        raise LifecycleError("review-interruption-subject-invalid", "pending result does not match its task packet")
    if task_result_freshness_required(state):
        validate_task_result(
            state,
            task,
            result,
            task["result"],
            repository_root=root,
            require_freshness=True,
            allow_non_accepting_outcome=True,
        )
    iterations = task.get("usageIterations", [])
    return {
        "runId": state["runId"],
        "taskId": task_id,
        "attempt": task["attempt"],
        "planDigest": state["planDigest"],
        "planRevision": state["planRevision"],
        "packet": dict(packet) if isinstance(packet, dict) else None,
        "sourceRevision": state["sourceRevision"],
        "result": dict(task["result"]),
        "findingIds": sorted(task.get("remediationFindingIds", [])),
        "budgetDigest": canonical_digest(state.get("budgets", {})),
        "runDeadlineAt": state.get("runDeadlineAt"),
        "attemptDeadlineAt": task.get("attemptDeadlineAt"),
        "usageTotals": dict(task.get("usageTotals") or {}),
        "usageIterationCount": len(iterations),
        "usageIterationDigest": canonical_digest(iterations),
    }


def _require_review_recovery(state_path: Path, state: dict[str, Any], blocker: dict[str, Any]) -> list[str]:
    previous = blocker.get("reviewSubject")
    if not isinstance(previous, dict) or not isinstance(previous.get("taskId"), str):
        raise LifecycleError("review-recovery-subject-missing", "technical blocker lacks a bound review subject")
    current = _technical_review_subject(state_path, state, previous["taskId"])
    if (
        set(previous) != set(current)
        or not isinstance(previous.get("usageTotals"), dict)
        or type(previous.get("usageIterationCount")) is not int
        or previous["usageIterationCount"] < 0
    ):
        raise LifecycleError("review-recovery-subject-invalid", "technical blocker subject shape is invalid")
    changing_usage = {"usageTotals", "usageIterationCount", "usageIterationDigest"}
    if {k: v for k, v in current.items() if k not in changing_usage} != {
        k: v for k, v in previous.items() if k not in changing_usage
    }:
        raise LifecycleError(
            "review-recovery-subject-mismatch", "technical recovery cannot change its review subject or caps"
        )
    task = find_task(state, previous["taskId"])
    iterations = task.get("usageIterations", [])
    count = previous["usageIterationCount"]
    if len(iterations) < count or canonical_digest(iterations[:count]) != previous["usageIterationDigest"]:
        raise LifecycleError("review-recovery-usage-reset", "technical recovery cannot discard usage history")
    for metric, value in previous["usageTotals"].items():
        actual = current["usageTotals"].get(metric)
        if type(value) in (int, float) and (type(actual) not in (int, float) or actual < value):
            raise LifecycleError("review-recovery-usage-reset", "technical recovery cannot reset accrued usage")
    for name in ("runDeadlineAt", "attemptDeadlineAt"):
        _require_review_deadline(current[name])
    return _require_review_capacity(state, task)


def _require_review_capacity(state: dict[str, Any], task: dict[str, Any]) -> list[str]:
    budgets = state.get("budgets", {})
    totals = task.get("usageTotals") or {}
    missing_token_tasks = []
    measured_tokens = []
    # Plan adoption resets attempt numbers but preserves cumulative usage.
    usage = [item for item in state["tasks"] if item.get("attempt") or item.get("usageTotals")]
    for item in usage:
        value = (item.get("usageTotals") or {}).get("reportedTokens")
        if value is None:
            missing_token_tasks.append(item["id"])
        elif type(value) not in (int, float) or value < 0 or (type(value) is float and not isfinite(value)):
            raise LifecycleError("review-recovery-token-usage-invalid", "reported token usage is malformed")
        else:
            measured_tokens.append(value)
    if totals.get("reportedTokens") is not None:
        _require_known_capacity(totals["reportedTokens"], budgets.get("maxReportedTokensPerTask"))
    if measured_tokens:
        _require_known_capacity(sum(measured_tokens), budgets.get("maxReportedTokensPerRun"))

    _require_known_capacity(totals.get("iterations"), budgets.get("maxUsageIterationsPerAttempt"))
    _require_known_capacity(totals.get("toolCalls"), budgets.get("maxToolCallsPerTask"))
    cap = budgets.get("maxToolCallsPerRun")
    if type(cap) in (int, float):
        calls = [(item.get("usageTotals") or {}).get("toolCalls") for item in usage]
        _require_known_capacity(sum(calls) if all(type(v) in (int, float) for v in calls) else None, cap)
    return missing_token_tasks


def _require_known_capacity(used: Any, cap: Any) -> None:
    if type(cap) in (int, float):
        if type(used) not in (int, float):
            raise LifecycleError("review-recovery-budget-unavailable", "declared remaining capacity is unavailable")
        if used >= cap:
            raise LifecycleError("review-recovery-budget-exhausted", "declared review capacity is exhausted")


def _require_review_deadline(value: Any) -> None:
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if deadline.tzinfo is None or deadline.utcoffset() is None:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise LifecycleError(
            "review-recovery-deadline-unavailable", "technical recovery requires an absolute deadline"
        ) from None
    if datetime.now(UTC) >= deadline:
        raise LifecycleError("review-recovery-deadline-expired", "technical recovery cannot extend an expired deadline")


@workflow_transaction
def pause_for_external_action(
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int,
    action_id: str,
    receipt_path: str,
    reason: str,
) -> dict[str, Any]:
    state = load_for_update(state_path, operation_id=operation_id, expected_revision=expected_revision)
    if state["phase"] not in EXTERNAL_ACTION_PHASES:
        raise LifecycleError(
            "invalid-phase",
            "external action pause requires RUNNING, FINAL_AUDIT or a legacy execution phase",
        )
    if not action_id:
        raise LifecycleError("invalid-external-action", "action_id is required")
    previous = state["phase"]
    expected_receipt = normalize_repo_path(receipt_path, label="external action receipt")
    state["phase"] = "WAITING_FOR_EXTERNAL_ACTION"
    state["externalAction"] = {
        "actionId": action_id,
        "reason": reason,
        "resumePhase": previous,
        "expectedReceiptPath": expected_receipt,
    }
    commit_state(
        state_path=state_path,
        state=state,
        operation_id=operation_id,
        event_type="external-action-paused",
        payload={"previousPhase": previous, "externalAction": state["externalAction"]},
    )
    return status(state_path)


@workflow_transaction
def resume_external_action(
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int,
    receipt_path: str,
    reason: str,
) -> dict[str, Any]:
    state = load_for_update(state_path, operation_id=operation_id, expected_revision=expected_revision)
    if state["phase"] != "WAITING_FOR_EXTERNAL_ACTION":
        raise LifecycleError("invalid-phase", "external action resume requires WAITING_FOR_EXTERNAL_ACTION phase")
    external_action = state.get("externalAction")
    if not isinstance(external_action, dict):
        raise LifecycleError("invalid-workflow-state", "external action state is missing")
    receipt_rel = normalize_repo_path(receipt_path, label="external action receipt")
    expected_receipt = external_action.get("expectedReceiptPath")
    if isinstance(expected_receipt, str) and receipt_rel != expected_receipt:
        raise LifecycleError("external-action-receipt-mismatch", "external action receipt path mismatch")
    root = package_root(state_path, state)
    if not (root / receipt_rel).is_file():
        raise LifecycleError("external-action-receipt-missing", "external action receipt is missing")
    receipt = read_json_object(root / receipt_rel, label="external action receipt")
    _validate_external_action_receipt(state, external_action, receipt)
    identity = artifact_identity(root, receipt_rel, receipt)
    resume_phase = external_action.get("resumePhase")
    if not isinstance(resume_phase, str) or resume_phase not in EXTERNAL_ACTION_PHASES:
        raise LifecycleError("invalid-workflow-state", "external action resumePhase is invalid")
    state["phase"] = resume_phase
    state["externalActionReceipt"] = identity
    state["externalAction"] = None
    if isinstance(state.get("blocker"), dict) and state["blocker"].get("scope") == "external":
        state["blocker"] = None
    commit_state(
        state_path=state_path,
        state=state,
        operation_id=operation_id,
        event_type="external-action-resumed",
        payload={"resumePhase": resume_phase, "receipt": identity, "reason": reason},
    )
    return status(state_path)


def _validate_external_action_receipt(
    state: dict[str, Any],
    external_action: dict[str, Any],
    receipt: dict[str, Any],
) -> None:
    if receipt.get("schemaVersion") != "agent-external-action-receipt.v1":
        raise LifecycleError("invalid-external-action-receipt", "external action receipt schemaVersion is unsupported")
    expected = {
        "runId": state.get("runId"),
        "packageId": state.get("packageId"),
        "planRevision": state.get("planRevision"),
        "planDigest": state.get("planDigest"),
        "sourceRevision": state.get("sourceRevision"),
        "actionId": external_action.get("actionId"),
        "status": "PASS",
    }
    for key, value in expected.items():
        if receipt.get(key) != value:
            raise LifecycleError("external-action-receipt-lineage-mismatch", f"external action receipt {key} mismatch")
    evidence_ids = receipt.get("evidenceIds")
    if (
        not isinstance(evidence_ids, list)
        or not evidence_ids
        or not all(isinstance(item, str) and item for item in evidence_ids)
    ):
        raise LifecycleError("invalid-external-action-receipt", "external action receipt evidenceIds are required")
