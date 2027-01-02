"""Read signed same-attempt history for comparison only. Never authorize a transition."""

from __future__ import annotations

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.operator_signature import verify_operator_subject
from agent_lifecycle.contracts.workflow_state_schemas import COMMITTED_RESULT_V1
from agent_lifecycle.workflow.artifacts import require_artifact_identity
from agent_lifecycle.workflow.attempt_budget_limits import cumulative_bounds

_INVALID = "active-budget-amendment-invalid"
SUBJECT_VERSION = "agent-active-budget-amendment.v2"


def _pairs(
    events: dict,
    start: dict,
    task: dict,
    *,
    running: bool = False,
) -> list[tuple[dict, dict]]:
    pending = None
    pairs = []
    for event in events.values():
        kind, payload = event["eventType"], event["payload"]
        if event["stateRevision"] <= start["stateRevision"] or payload.get("taskId") != task["id"]:
            continue
        if kind not in {"budget-decision-required", "budget-decision-applied"}:
            continue
        if type(payload.get("attempt")) is not int or payload["attempt"] != task["attempt"]:
            raise LifecycleError(_INVALID, "Different attempt in budget history")
        if kind == "budget-decision-required" and pending is None:
            pending = event
        elif (
            kind == "budget-decision-applied"
            and pending is not None
            and pending["stateRevision"] + 1 == event["stateRevision"]
            and payload.get("action") == "continue-same-route"
        ):
            pairs.append((pending, event))
            pending = None
        else:
            raise LifecycleError(_INVALID, "Incomplete attempt budget history")
    if running:
        # The caller verified the ledger and acknowledged event bundle. A first
        # observation still needs the exact start and no trace of a decision.
        if not pairs and (
            events.get(start["operationId"]) != start or "budgetDecision" in task or "budgetDecisionApplied" in task
        ):
            raise LifecycleError(_INVALID, "Missing native start or prior budget decisions")
        if pending is not None:
            raise LifecycleError(_INVALID, "Incomplete attempt budget history")
    elif pending is None or pending is not next(reversed(events.values())):
        raise LifecycleError(_INVALID, "Missing current budget pause")
    return pairs


def _prior_subject(bound, store, pause: dict, event: dict) -> tuple[dict, str]:
    operation = event["operationId"]
    if store is None:
        raise LifecycleError(_INVALID, "Previous amendment requires a pinned transition")
    replay = store.read_budget_amendment_result(operation, canonical_digest(bound.state))
    result = replay.get("result")
    if (
        replay.get("status") != "COMMITTED"
        or replay.get("publicationStatus") != "ACK"
        or not isinstance(result, dict)
        or result.get("schemaVersion") != COMMITTED_RESULT_V1
        or result["afterRevision"] != event["stateRevision"]
    ):
        raise LifecycleError(_INVALID, "Previous amendment lacks its acknowledged result")
    record = require_artifact_identity(bound.root, result["semanticResultRef"], label="applied amendment")
    subject, signature = record.get("subject"), record.get("signature")
    if (
        not isinstance(subject, dict)
        or not isinstance(signature, dict)
        or not isinstance(signature.get("path"), str)
        or record.get("eventDigest") != canonical_digest(event)
    ):
        raise LifecycleError(_INVALID, "Applied amendment record differs from native event")
    proof = verify_operator_subject(
        {**bound.state, "stateRevision": pause["stateRevision"]},
        "budget-amendment",
        root=bound.root,
        signature_path=signature["path"],
        observed_at=event["recordedAt"],
        operation_id=operation,
        subject=subject,
    )
    if not proof or proof["signatureVerified"] is not True or proof["artifact"] != signature:
        raise LifecycleError(_INVALID, "Previous amendment signature differs from its committed record")
    return subject, result["resultDigest"]


def _require_applied_receipt(bound, event, subject, pending):
    ref = event["payload"].get("decisionReceipt")
    if not isinstance(ref, dict):
        raise LifecycleError(_INVALID, "Missing applied budget receipt")
    usage = require_artifact_identity(bound.root, pending["usageReceipt"], label="prior budget usage")
    if canonical_digest(usage) != pending["usageReceiptDigest"]:
        raise LifecycleError(_INVALID, "Prior usage differs from the applied budget decision")
    receipt = require_artifact_identity(bound.root, ref, label="applied budget receipt")
    expected = {
        "schemaVersion": "agent-lifecycle-budget-decision-receipt.v1",
        "runId": bound.state["runId"],
        "packageId": bound.state["packageId"],
        "sourceRevision": bound.state["sourceRevision"],
        "taskId": bound.task["id"],
        "attempt": bound.task["attempt"],
        "selectedAction": "continue-same-route",
        "expectedWorkflowRevision": event["stateRevision"],
        "capDeltas": subject["capDeltas"],
        "priorRouteDecisionDigest": bound.task["attemptModelRoute"]["decisionDigest"],
        "usageReceipt": pending["usageReceipt"],
        "usageReceiptDigest": pending["usageReceiptDigest"],
    }
    if canonical_digest({k: receipt.get(k) for k in expected}) != canonical_digest(expected):
        raise LifecycleError(_INVALID, "Applied receipt differs from signed amendment")
    return ref, usage


def previous_limits(bound, store, start, limits, wall, rework, accounting, deadline):
    """Rebuild earlier absolute limits from the signed chain in native event order."""
    task = bound.task
    lineage: dict[str, object] = {
        "baseDigest": canonical_digest(
            {
                "profile": task.get("attemptRiskExecutionProfile"),
                "strategy": task.get("attemptExecutionStrategy"),
                "route": task["attemptModelRoute"],
                "limits": limits._asdict(),
            }
        ),
        "previous": None,
    }
    bounds: dict[str, int] = {}
    last = usage = pending_ref = None
    running = bound.state["phase"] == "RUNNING"
    for pause, event in _pairs(bound.events, start, task, running=running):
        subject, result_digest = _prior_subject(bound, store, pause, event)
        pending_ref = pause["payload"].get("decisionReceipt")
        if not isinstance(pending_ref, dict) or not isinstance(subject.get("accounting"), dict):
            raise LifecycleError(_INVALID, "Missing budget history binding")
        pending = require_artifact_identity(bound.root, pending_ref, label="prior budget pause")
        prefix = {k: v for k, v in bound.events.items() if v["stateRevision"] <= pause["stateRevision"]}
        updated = limits.amended(subject.get("capDeltas"), wall_ceiling=wall, rework_ceiling=rework)
        expected = {
            "schemaVersion": SUBJECT_VERSION,
            "action": "continue-same-route",
            "taskId": task["id"],
            "attempt": task["attempt"],
            "startDigest": canonical_digest(start),
            "deadlineAt": deadline,
            "journalDigest": canonical_digest(prefix),
            "route": task["attemptModelRoute"],
            "riskProfile": task.get("attemptRiskExecutionProfile"),
            "executionStrategy": task.get("attemptExecutionStrategy"),
            "pendingDecision": pending_ref,
            "usageReceipt": pending.get("usageReceipt"),
            "previousLimits": limits._asdict(),
            "effectiveLimits": updated._asdict(),
            "lineage": lineage,
        }
        if (
            canonical_digest({k: subject.get(k) for k in expected}) != canonical_digest(expected)
            or subject["accounting"].get("bindingDigest") != accounting["bindingDigest"]
            or pending.get("expectedWorkflowRevision") != pause["stateRevision"]
            or not isinstance(pending.get("usageReceipt"), dict)
            or not isinstance(pending.get("usageReceiptDigest"), str)
        ):
            raise LifecycleError(_INVALID, "Signed amendment differs from attempt history")
        last, usage = _require_applied_receipt(bound, event, subject, pending)
        bounds = cumulative_bounds(bounds, usage.get("usage"))
        lineage["previous"] = {
            "operationId": event["operationId"],
            "revision": event["stateRevision"],
            "resultDigest": result_digest,
            "amendmentDigest": canonical_digest(subject),
        }
        limits = updated
    applied = task.get("budgetDecisionApplied")
    if (last is not None or applied is not None) and (
        not isinstance(applied, dict)
        or last is None
        or applied.get("selectedAction") != "continue-same-route"
        or canonical_digest(applied.get("pendingDecisionReceipt")) != canonical_digest(pending_ref)
        or any(applied.get(k) != last[k] for k in ("path", "bytes", "sha256"))
    ):
        raise LifecycleError(_INVALID, "Task and previous budget amendment differ")
    return limits, lineage, usage, bounds
