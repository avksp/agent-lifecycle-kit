"""Reconstruct a signed same-attempt proposal. No budget or dispatch permission is granted."""

from __future__ import annotations

from datetime import datetime
from math import ceil
from pathlib import Path
from typing import NamedTuple

from agent_lifecycle.accounting.workflow_state_store import WorkflowStore
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.deadline_schemas import utc_microseconds
from agent_lifecycle.contracts.operator_signature import operator_observed_at, verify_operator_subject
from agent_lifecycle.contracts.paths import normalize_repo_path
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7
from agent_lifecycle.workflow.artifacts import (
    artifact_path,
    package_root,
    require_artifact_identity,
    task_attempt_limit,
)
from agent_lifecycle.workflow.attempt_budget_limits import (
    CAP_FIELDS,
    AttemptLimits,
    cumulative_bounds,
    evaluate_attempt_limits,
    validate_attempt_limits,
)
from agent_lifecycle.workflow.attempt_rework_budget import recorded_rework_rounds
from agent_lifecycle.workflow.authorization import _read_operator_envelope, verify_current_execution_grant
from agent_lifecycle.workflow.budget_amendment_history import SUBJECT_VERSION, previous_limits
from agent_lifecycle.workflow.budget_decisions import _budget_blocker, _has_budget_failure, _validate_pending_decision
from agent_lifecycle.workflow.budget_projection import require_budget_projection
from agent_lifecycle.workflow.events import current_task_starts, event_log_path, read_events
from agent_lifecycle.workflow.model_usage import validate_task_model_usage_receipt
from agent_lifecycle.workflow.plan_ownership import _verified_inventory
from agent_lifecycle.workflow.reviews import validate_task_result
from agent_lifecycle.workflow.risk_execution_gate import validate_attempt_risk_usage, validate_task_risk_profile
from agent_lifecycle.workflow.selectors import find_task
from agent_lifecycle.workflow.state import effective_deadline, load_state
from agent_lifecycle.workflow.task_snapshots import task_result_freshness_required
from agent_lifecycle.workflow.transactions import workflow_transaction

_INVALID = "active-budget-amendment-invalid"


class _AmendmentAuthority(NamedTuple):
    root: Path
    state: dict
    task: dict
    events: dict[str, dict]


def _journal(path: Path, state: dict) -> dict[str, dict]:
    events = {}
    for revision, event in enumerate(read_events(event_log_path(path, state), require_terminated=True), 2):
        key = event.get("operationId")
        if not isinstance(key, str) or not key or key in events or not isinstance(event.get("payload"), dict):
            raise LifecycleError(_INVALID, "Expected unique native operations")
        expected = {"runId": state["runId"], "packageId": state["packageId"], "stateRevision": revision}
        entry = {k: event.get(k) for k in ("eventType", "stateRevision", "recordedAt")}
        if not _matches_fields(event, expected) or canonical_digest(entry) != canonical_digest(
            state["operationLedger"].get(key)
        ):
            raise LifecycleError(_INVALID, "Native operation differs from state")
        events[key] = event
    if len(events) != state["stateRevision"] - 1 or set(events) != set(state["operationLedger"]):
        raise LifecycleError(_INVALID, "Missing native history")
    return events


def _snapshot(path: Path, root: Path, context: dict, task_id: str, operation_id: str) -> _AmendmentAuthority:
    state = load_state(path)
    if (
        canonical_digest(state) != context["stateDigest"]
        or package_root(path, state) != root
        or path != root / normalize_repo_path(context["canonicalStatePath"], label="bound workflow")
        or not task_result_freshness_required(state)
        or state["schemaVersion"] != WORKFLOW_STATE_V7
    ):
        raise LifecycleError(_INVALID, "Expected the pinned v7 workflow")
    if type(operation_id) is not str or not operation_id.strip() or operation_id in state["operationLedger"]:
        raise LifecycleError(_INVALID, "Expected a fresh operation")
    manifest, files = _verified_inventory(root, state, state["packetSet"])
    if (
        not files
        or manifest.get("status") != "FROZEN"
        or manifest["package"]["id"] != state["packageId"]
        or manifest.get("planRevision") != state["planRevision"]
        or manifest.get("baseRevision", {}).get("sha") != state["sourceRevision"]
    ):
        raise LifecycleError(_INVALID, "Frozen package differs from workflow")
    events = _journal(path, state)
    require_budget_projection(root, path, state, events, context["projection"])
    return _AmendmentAuthority(root, state, find_task(state, task_id), events)


def _subject(
    bound: _AmendmentAuthority,
    accounting: dict,
    deltas: dict,
    reason: str,
    observed_at: str,
    *,
    store: WorkflowStore | None = None,
) -> tuple[dict, dict]:
    state, task = bound.state, bound.task
    blocker, start = _paused_attempt(bound)
    pause, receipt = _bound_budget_evidence(bound, blocker)
    grant = verify_current_execution_grant(bound.root, state, bound.events.values(), failure_code=_INVALID)
    deadline, wall = _check_original_clock(bound, start, pause, observed_at)
    base = _prior_attempt_limits(bound, start, wall)
    previous, lineage, _, bounds = previous_limits(
        bound, store, start, base, wall, _rework_ceiling(state), accounting, deadline
    )
    cumulative_bounds(bounds, receipt.get("usage"))
    _require_route_overrun(state, _comparison_task(task, previous), receipt, task["budgetDecision"])
    if type(deltas) is not dict or type(reason) is not str or not reason.strip():
        raise LifecycleError(_INVALID, "Explicit reason and limits required")
    changes = dict(deltas)
    effective = previous.amended(changes, wall_ceiling=wall, rework_ceiling=_rework_ceiling(state))
    return {
        "schemaVersion": SUBJECT_VERSION,
        "lineage": lineage,
        "action": "continue-same-route",
        "reason": reason,
        "taskId": task["id"],
        "attempt": task["attempt"],
        "stateDigest": canonical_digest(state),
        "startDigest": canonical_digest(start),
        "journalDigest": canonical_digest(bound.events),
        "previousAuthorization": grant,
        "deadlineAt": deadline,
        "accounting": accounting,
        "pendingDecision": blocker["decisionReceipt"],
        "usageReceipt": task["budgetDecision"]["usageReceipt"],
        "route": task["attemptModelRoute"],
        "riskProfile": task.get("attemptRiskExecutionProfile"),
        "executionStrategy": task.get("attemptExecutionStrategy"),
        "previousLimits": previous._asdict(),
        "capDeltas": changes,
        "effectiveLimits": effective._asdict(),
    }, receipt


@workflow_transaction
def inspect_running_budget(
    state_path: Path,
    *,
    store: WorkflowStore,
    artifact_root: Path,
    task_id: str,
    operation_id: str,
    usage_identity: dict | None = None,
    expected_basis_digest: str | None = None,
    proposed_limits: dict | None = None,
) -> dict:
    """Compare absolute attempt limits on one observation without changing any allowance."""
    root = artifact_root.resolve(strict=True)
    context = store.read_budget_amendment_context(task_id)
    accounting = context["accounting"]
    bound = _snapshot(state_path, root, context, task_id, operation_id)
    state, task = bound.state, bound.task
    if (
        state["phase"] != "RUNNING"
        or task["status"] not in ("RUNNING", "VERIFYING")
        or state.get("closingWindow") is not None
        or state.get("blocker") is not None
        or task.get("blocker") is not None
        or type(task["attempt"]) is not int
        or task["attempt"] < 1
        or task.get("usageIterations") != []
    ):
        raise LifecycleError(_INVALID, "Expected an unblocked running attempt with a single receipt")
    start = _attempt_start(bound)
    verify_current_execution_grant(root, state, bound.events.values(), failure_code=_INVALID)
    observed = operator_observed_at()
    deadline, wall = _check_original_clock(bound, start, next(reversed(bound.events.values())), observed)
    base = _prior_attempt_limits(bound, start, wall)
    limits, lineage, receipt, bounds = previous_limits(
        bound, store, start, base, wall, _rework_ceiling(state), accounting, deadline
    )
    receipt = _current_usage(state_path, bound, start, observed, receipt, usage_identity)
    view = _comparison_task(task, limits)
    route = validate_task_model_usage_receipt(state, view, receipt, fail_on_invalid=False)
    if any(item["status"] == "FAIL" and item["id"] != "route-max-billable-tokens" for item in route["checks"]):
        raise LifecycleError(_INVALID, "Receipt does not match the running route")
    checks = _receipt_checks(view, receipt, route)
    bounds = cumulative_bounds(bounds, receipt["usage"])
    rounds = recorded_rework_rounds(state_path, state, task, bound.events)
    store.require_current_budget_amendment_context(
        context["stateDigest"], accounting["revision"], operation_id, context["projection"]
    )
    now = utc_microseconds(operator_observed_at())
    if not utc_microseconds(observed) <= now < datetime.fromisoformat(deadline):
        raise LifecycleError(_INVALID, "Running budget inspection requires an open native clock")
    elapsed = ceil((now - datetime.fromisoformat(task["attemptStartedAt"])).total_seconds())

    def evaluate(caps: AttemptLimits) -> dict:
        return evaluate_attempt_limits(
            caps._asdict(),
            receipt["usage"],
            rework_rounds=rounds,
            elapsed_wall_seconds=max(elapsed, bounds.get("wallSeconds", elapsed)),
            local_invocations=bounds.get("invocations"),
            local_tokens=bounds.get("billableTokens"),
        )

    report = {
        "taskId": task_id,
        "attempt": task["attempt"],
        "deadlineAt": deadline,
        "status": "DATA_CANDIDATE",
        "stage": task["status"],
        "resultDigest": task["result"]["sha256"] if task["status"] == "VERIFYING" else None,
        "nativePermissionGranted": False,
        "financialAdmission": False,
        "stateDigest": context["stateDigest"],
        "lineage": lineage,
        "effectiveLimits": limits._asdict(),
        "usageReceiptDigest": canonical_digest(receipt),
        "receiptComparison": checks,
        "routeBudgetExceeded": _has_budget_failure(route)
        or ("billableTokens" in bounds and bounds["billableTokens"] > limits.maxBillableTokens),
        "knownUsageBounds": bounds,
    }
    # Bind stable evidence including the acknowledged projection, reservations
    # and counters. Elapsed time is measured afresh from the original start.
    basis = canonical_digest({"context": context, "attempt": report, "reworkRounds": rounds})
    report.update(basisDigest=basis, limitValidation=evaluate(limits))
    if proposed_limits is not None or expected_basis_digest is not None:
        if proposed_limits is None or expected_basis_digest != basis:
            raise LifecycleError(_INVALID, "Expected changed limits and the current attempt budget basis")
        proposed = limits.amended(proposed_limits, wall_ceiling=wall, rework_ceiling=_rework_ceiling(state))
        report.update(proposedLimits=proposed._asdict(), proposedLimitValidation=evaluate(proposed))
    return report


def _current_usage(
    state_path: Path,
    bound: _AmendmentAuthority,
    start: dict,
    observed: str,
    receipt: dict | None,
    usage_identity: dict | None,
) -> dict:
    submission = _submission_event(bound, start, observed)
    if submission is not None:
        if usage_identity is not None:
            raise LifecycleError(_INVALID, "Submitted usage cannot be replaced")
        receipt = _submitted_usage(state_path, bound)
    elif usage_identity is not None:
        if type(usage_identity) is not dict:
            raise LifecycleError(_INVALID, "Expected a receipt identity")
        receipt = require_artifact_identity(bound.root, usage_identity, label="running usage")
    if (
        not receipt
        or receipt.get("schemaVersion") != "agent-lifecycle-model-usage-receipt.v1"
        or not _matches_fields(receipt, {"attempt": bound.task["attempt"]})
    ):
        raise LifecycleError(_INVALID, "Expected a bound v1 attempt receipt")
    return receipt


def _submission_event(bound: _AmendmentAuthority, start: dict, observed: str) -> dict | None:
    """Reconcile the task stage with the native submission event."""
    task = bound.task
    commits = [
        event
        for event in bound.events.values()
        if event["stateRevision"] > start["stateRevision"]
        and event["eventType"] == "task-result-committed"
        and event["payload"].get("taskId") == task["id"]
    ]
    result, usage = task.get("result"), task.get("modelUsageReceipt")
    if task["status"] == "RUNNING":
        if commits or result is not None or usage is not None:
            raise LifecycleError(_INVALID, "Running attempt already contains a submission")
        return None
    if len(commits) != 1 or not isinstance(result, dict) or not isinstance(usage, dict):
        raise LifecycleError(_INVALID, "Expected a single submitted result and usage receipt")
    event = commits[0]
    expected = {"attempt": task["attempt"], "result": result, "modelUsageReceipt": _resource_identity(usage)}
    if (
        not _matches_fields(event["payload"], expected)
        or result.get("path") != artifact_path(task, "result", task["attempt"])
        or not utc_microseconds(start["recordedAt"])
        <= utc_microseconds(event["recordedAt"])
        <= utc_microseconds(observed)
    ):
        raise LifecycleError(_INVALID, "Submitted evidence differs from the current attempt")
    return event


def _submitted_usage(state_path: Path, bound: _AmendmentAuthority) -> dict:
    task = bound.task
    result, usage = task["result"], task["modelUsageReceipt"]
    value = require_artifact_identity(bound.root, result, label="submitted result")
    validate_task_result(
        bound.state,
        task,
        value,
        result,
        repository_root=bound.root,
        snapshot_path=state_path,
        require_freshness=True,
        allow_non_accepting_outcome=True,
    )
    receipt = require_artifact_identity(bound.root, usage, label="submitted usage")
    summary = {key: receipt.get(key) for key in ("usage", "operationId", "host", "modelClass")}
    validation = usage.get("validation")
    if (
        not _matches_fields(usage, summary)
        or not isinstance(validation, dict)
        or validation.get("receiptDigest") != usage["sha256"]
    ):
        raise LifecycleError(_INVALID, "Submitted usage differs from its recorded summary")
    return receipt


@workflow_transaction
def verify_budget_amendment(
    state_path: Path,
    *,
    store: WorkflowStore,
    artifact_root: Path,
    task_id: str,
    operation_id: str,
    signature_path: str,
    cap_deltas: dict,
    reason: str,
) -> dict:
    """Inspect current evidence twice under the workflow lock. Application requires its own atomic checks."""
    root = artifact_root.resolve(strict=True)
    first = None
    pinned = None
    for _ in range(2):
        context = store.read_budget_amendment_context(task_id)
        identity = canonical_digest(context)
        if pinned is not None and identity != pinned:
            raise LifecycleError(_INVALID, "Workflow or accounting changed during inspection")
        pinned = identity
        accounting = context["accounting"]
        bound = _snapshot(state_path, root, context, task_id, operation_id)
        observed = operator_observed_at()
        subject, receipt = _subject(bound, accounting, cap_deltas, reason, observed, store=store)
        rounds = recorded_rework_rounds(state_path, bound.state, bound.task, bound.events)
        proof = verify_operator_subject(
            bound.state,
            "budget-amendment",
            root=root,
            signature_path=signature_path,
            observed_at=observed,
            operation_id=operation_id,
            subject=subject,
        )
        if not proof or proof["signatureVerified"] is not True:
            raise LifecycleError(_INVALID, "Required operator decision missing")
        candidate = {
            "status": "DATA_CANDIDATE",
            "amendmentDigest": canonical_digest(subject),
            "operatorSignature": proof,
            "nativePermissionGranted": False,
            "financialAdmission": False,
        }
        if first is not None and first != candidate:
            raise LifecycleError(_INVALID, "Proposal changed during inspection")
        first = candidate
        signature_artifact = proof["artifact"]
    # Complete all file reads before the final journal and time observations.
    envelope, artifact = _read_operator_envelope(root, signature_artifact["path"])
    if artifact != signature_artifact:
        raise LifecycleError(_INVALID, "Signature changed during inspection")
    store.require_current_budget_amendment_context(
        context["stateDigest"], accounting["revision"], operation_id, context["projection"]
    )
    now = utc_microseconds(operator_observed_at())
    expires = utc_microseconds(envelope["payload"]["expiresAt"])
    if not utc_microseconds(observed) <= now < min(expires, datetime.fromisoformat(subject["deadlineAt"])):
        raise LifecycleError(_INVALID, "Budget amendment requires an open native clock")
    elapsed = ceil((now - datetime.fromisoformat(bound.task["attemptStartedAt"])).total_seconds())
    return {
        **candidate,
        "receiptComparison": _receipt_comparison(bound, receipt, subject),
        "limitValidation": {
            key: evaluate_attempt_limits(
                subject[key], receipt["usage"], rework_rounds=rounds, elapsed_wall_seconds=elapsed
            )
            for key in ("previousLimits", "effectiveLimits")
        },
    }


def _comparison_task(task: dict, limits: AttemptLimits) -> dict:
    # A plan-level fallback must not replace the verified binding of this attempt.
    comparison = {key: task.get(key) for key in ("id", "attempt", "usageIterations")}
    comparison["attemptModelRoute"] = {**task["attemptModelRoute"], "maxBillableTokens": limits.maxBillableTokens}
    overlay = limits._asdict()
    for key in ("attemptRiskExecutionProfile", "attemptExecutionStrategy"):
        binding = task.get(key)
        if isinstance(binding, dict) and binding:
            comparison[key] = {**binding, "resourceCaps": {**binding["resourceCaps"], **overlay}}
    return comparison


def _receipt_comparison(bound: _AmendmentAuthority, receipt: dict, subject: dict) -> dict:
    """Compare receipt counters only. Never return a modified route, profile or authorization."""
    comparison = {}
    for key in ("previousLimits", "effectiveLimits"):
        view = _comparison_task(bound.task, AttemptLimits.from_dict(subject[key]))
        if key == "previousLimits":
            # Already matched against this exact receipt by _require_route_overrun.
            route = bound.task["budgetDecision"]["usageValidation"]
        else:
            route = validate_task_model_usage_receipt(bound.state, view, receipt, fail_on_invalid=False)
        comparison[key] = _receipt_checks(view, receipt, route)
    return comparison


def _receipt_checks(view, receipt, route):
    try:
        risk = validate_attempt_risk_usage(view, receipt)
    except LifecycleError as error:
        if error.code != "risk-usage-cap-exceeded":
            raise
        risk = error.details
    if not risk:
        raise LifecycleError(_INVALID, "Expected a bound attempt risk comparison")
    token_checks = [item for item in route["checks"] if item["id"] == "route-max-billable-tokens"]
    return [*token_checks, *risk["checks"]]


def _paused_attempt(bound: _AmendmentAuthority) -> tuple[dict, dict]:
    state, task = bound.state, bound.task
    if (
        state["phase"] != "WAITING_FOR_BUDGET_DECISION"
        or state.get("closingWindow") is not None
        or task["status"] != "RUNNING"
        or type(task["attempt"]) is not int
        or task["attempt"] < 1
    ):
        raise LifecycleError(_INVALID, "Budget amendment requires a managed v7 attempt paused for a budget decision")
    blocker = _budget_blocker(state, task)
    if type(blocker.get("attempt")) is not int or canonical_digest(blocker) != canonical_digest(task.get("blocker")):
        raise LifecycleError(_INVALID, "Workflow and task budget blockers differ")
    return blocker, _attempt_start(bound)


def _attempt_start(bound):
    state, task = bound.state, bound.task
    start = current_task_starts(bound.events).get(task["id"])
    expected = {
        "attempt": task["attempt"],
        "planDigest": state["planDigest"],
        "sourceRevision": state["sourceRevision"],
    }
    if start is None or type(start["stateRevision"]) is not int or not _matches_fields(start["payload"], expected):
        raise LifecycleError(_INVALID, "Attempt requires its exact native start")
    return start


def _check_original_clock(bound: _AmendmentAuthority, start: dict, pause: dict, observed_at: str) -> tuple[str, int]:
    state, task = bound.state, bound.task
    observed = utc_microseconds(observed_at)
    deadline = effective_deadline(state, task=task, observed_at=observed)
    if (
        deadline["authorizationRefusalCode"]
        or deadline["technicalDeadlineExpired"]
        or not deadline["effectiveDeadlineAt"]
    ):
        raise LifecycleError(_INVALID, "Budget amendment requires an open native clock")
    original_wall = _native_wall_window(state, task, start, pause, observed)
    _check_budget_chronology(bound, start, observed)
    return deadline["effectiveDeadlineAt"], original_wall


def _check_budget_chronology(bound: _AmendmentAuthority, start: dict, observed: datetime) -> None:
    try:
        previous = datetime.fromisoformat(start["recordedAt"])
        for event in bound.events.values():
            if event["stateRevision"] <= start["stateRevision"] or event["payload"].get("taskId") != bound.task["id"]:
                continue
            if event["eventType"] in {"budget-decision-required", "budget-decision-applied"}:
                current = datetime.fromisoformat(event["recordedAt"])
                if not previous <= current <= observed:
                    raise ValueError
                previous = current
    except (KeyError, OverflowError, TypeError, ValueError):
        raise LifecycleError(_INVALID, "Budget decision chronology differs from the attempt clock") from None


def _native_wall_window(state: dict, task: dict, start: dict, pause: dict, observed: datetime) -> int:
    try:
        beginning = datetime.fromisoformat(task["attemptStartedAt"])
        hard_end = min(
            datetime.fromisoformat(task["attemptDeadlineAt"]), datetime.fromisoformat(state["runDeadlineAt"])
        )
        started = datetime.fromisoformat(start["recordedAt"])
        paused = datetime.fromisoformat(pause["recordedAt"])
        if not beginning <= started <= paused <= observed < hard_end:
            raise ValueError
        clocks = {key: task[key] for key in ("attemptStartedAt", "attemptDeadlineAt")}
        if clocks != start["payload"].get("attemptClocks"):
            raise ValueError
        hard_window = hard_end - beginning
        return hard_window.days * 86400 + hard_window.seconds
    except (KeyError, OverflowError, TypeError, ValueError):
        raise LifecycleError(_INVALID, "Original attempt and run clocks must provide exact wall bounds") from None


def _bound_budget_evidence(bound: _AmendmentAuthority, blocker: dict) -> tuple[dict, dict]:
    state, task = bound.state, bound.task
    decision_identity, recorded = blocker.get("decisionReceipt"), task.get("budgetDecision")
    if (
        not isinstance(decision_identity, dict)
        or not isinstance(recorded, dict)
        or any(recorded.get(key) != decision_identity.get(key) for key in ("path", "bytes", "sha256"))
    ):
        raise LifecycleError(_INVALID, "Pending decision identity differs from the native task")
    latest = next(reversed(bound.events.values()), None)
    envelope = {"eventType": "budget-decision-required", "stateRevision": state["stateRevision"]}
    if latest is None or not _matches_fields(latest, envelope):
        raise LifecycleError(_INVALID, "Pending budget decision lacks its exact native event")
    payload = {"taskId": task["id"], "attempt": task["attempt"], "decisionReceipt": decision_identity}
    if not _matches_fields(latest["payload"], payload):
        raise LifecycleError(_INVALID, "Pending budget decision lacks its exact native event")
    pending = require_artifact_identity(bound.root, decision_identity, label="pending budget decision")
    pending_lineage = {"attempt": task["attempt"], "expectedWorkflowRevision": state["stateRevision"]}
    if not _matches_fields(pending, pending_lineage):
        raise LifecycleError(_INVALID, "Pending budget decision does not bind the exact attempt and revision")
    _validate_pending_decision(state, task, pending, "continue-same-route")
    usage_identity = pending.get("usageReceipt")
    if not isinstance(usage_identity, dict) or usage_identity != recorded.get("usageReceipt"):
        raise LifecycleError(_INVALID, "Pending budget decision and native pause bind different usage")
    usage = require_artifact_identity(bound.root, usage_identity, label="budget overrun usage")
    if canonical_digest(usage) != pending.get("usageReceiptDigest"):
        raise LifecycleError(_INVALID, "Budget overrun usage differs from its pending decision")
    if not _matches_fields(usage, {"attempt": task["attempt"]}):
        raise LifecycleError(_INVALID, "Budget overrun usage does not bind the exact attempt")
    return latest, usage


def _require_route_overrun(state: dict, task: dict, receipt: dict, recorded: dict) -> None:
    if receipt.get("schemaVersion") != "agent-lifecycle-model-usage-receipt.v1" or task.get("usageIterations") != []:
        raise LifecycleError(_INVALID, "One bound attempt receipt is required for comparison")
    validation = validate_task_model_usage_receipt(state, task, receipt, fail_on_invalid=False)
    failed = [item["id"] for item in validation["checks"] if item["status"] == "FAIL"]
    if failed != ["route-max-billable-tokens"] or canonical_digest(validation) != canonical_digest(
        recorded.get("usageValidation")
    ):
        raise LifecycleError(_INVALID, "Measured route overrun differs from the pause evidence")


def _matches_fields(actual: dict, expected: dict) -> bool:
    return canonical_digest({key: actual.get(key) for key in expected}) == canonical_digest(expected)


def _prior_attempt_limits(bound: _AmendmentAuthority, start: dict, original_wall: int) -> AttemptLimits:
    task = bound.task
    profile = task.get("attemptRiskExecutionProfile")
    strategy = task.get("attemptExecutionStrategy")
    route = task.get("attemptModelRoute")
    if (
        not isinstance(route, dict)
        or not _matches_fields(route, {"attempt": task["attempt"], "operationId": start["operationId"]})
        or (profile is None and strategy is None)
    ):
        raise LifecycleError("budget-attempt-measurements-unavailable", "Frozen attempt resource caps are unavailable")
    strategy_identity = _resource_identity(strategy) if strategy is not None else None
    if not _matches_fields(start["payload"], {"executionStrategy": strategy_identity}):
        raise LifecycleError(_INVALID, "Original native start and execution strategy identities differ")
    candidates = [{"maxWallSeconds": original_wall, "maxReworkRounds": _rework_ceiling(bound.state)}]
    if profile is not None:
        artifact, caps = _read_resource_limits(bound, profile, route)
        validate_task_risk_profile(
            bound.state,
            task,
            artifact,
            operation_id=start["operationId"],
            source_revision=bound.state["sourceRevision"],
            repository_root=bound.root,
        )
        candidates.append(caps)
    if strategy is not None:
        _, caps = _read_resource_limits(bound, strategy, route)
        candidates.append(caps)
    return AttemptLimits.from_dict(
        {field: min(caps[field] for caps in candidates if field in caps) for field in CAP_FIELDS}
    )


def _resource_identity(binding: dict) -> dict:
    return {key: binding.get(key) for key in ("path", "sha256", "bytes")}


def _read_resource_limits(bound: _AmendmentAuthority, binding: dict, route: dict) -> tuple[dict, dict[str, int]]:
    artifact = require_artifact_identity(bound.root, _resource_identity(binding), label="attempt resource authority")
    caps = artifact.get("resourceCaps")
    original_route = {key: value for key, value in route.items() if key != "attempt"}
    expected = {"resourceCaps": binding.get("resourceCaps"), "modelRoute": original_route}
    if (
        not isinstance(caps, dict)
        or not _matches_fields(artifact, expected)
        or not _matches_fields(binding, {"attempt": bound.task["attempt"]})
    ):
        raise LifecycleError(_INVALID, "Original attempt resource caps differ from the bound artifact")
    if not _matches_fields(caps, {"maxBillableTokens": route.get("maxBillableTokens")}):
        raise LifecycleError(_INVALID, "Original route and resource token limits differ")
    limits = {
        "maxBillableTokens": caps.get("maxBillableTokens"),
        "maxInvocations": caps.get("maxInvocations"),
        "maxWallSeconds": caps.get("maxWallSeconds"),
        "maxReworkRounds": caps.get("maxReworkRounds", _rework_ceiling(bound.state)),
    }
    validate_attempt_limits(limits)
    return artifact, limits


def _rework_ceiling(state: dict) -> int:
    if state.get("budgets", {}).get("remediationMode") not in {"ask", "bounded-auto"}:
        return 0
    return task_attempt_limit(state["budgets"]) - 1
