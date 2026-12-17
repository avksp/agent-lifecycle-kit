"""Read-only workflow projections."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts.canonical import canonical_bytes, sha256_hex
from agent_lifecycle.contracts.workflow_state_authority import read_workflow_authority_with_bytes
from agent_lifecycle.contracts.workflow_state_schemas import has_current_workflow_semantics
from agent_lifecycle.workflow.selectors import active_tasks, ready_tasks, rework_tasks
from agent_lifecycle.workflow.state import (
    EXECUTION_PHASES,
    TERMINAL_PHASES,
    effective_deadline,
    load_state,
    summarize_state,
)
from agent_lifecycle.workflow.transition_contract import build_action


def status(state_path: Path, *, full: bool | None = None) -> dict[str, Any]:
    """Project status. The CLI passes a boolean, while mutation replies omit it."""
    raw = None
    if full is False:
        state, raw = read_workflow_authority_with_bytes(state_path)
    else:
        state = load_state(state_path)
    budgets = state.get("budgets")
    validation_accounting = {
        "mode": "DECLARED_ONLY",
        "declaredMaxPerTask": budgets.get("maxValidationRunsPerTask") if isinstance(budgets, dict) else None,
        "observedRuns": None,
        "enforcement": "NOT_ENFORCED_FOR_EXTERNAL_COMMANDS",
        "stateCounterSemantics": "UNVERIFIED_LEGACY_COUNTER",
    }
    now = datetime.now(UTC)
    deadlines = {
        "deadline": effective_deadline(state, observed_at=now),
        "taskDeadlines": {
            task["id"]: effective_deadline(state, task=task, observed_at=now)
            for task in state["tasks"]
            if task.get("status") in {"RUNNING", "VERIFYING"}
        },
    }
    if full:
        return {
            "schemaVersion": "agent-workflow-status-full.v1",
            "state": state,
            **deadlines,
            "nextAction": next_action(state),
            "validationAccounting": validation_accounting,
        }
    summary = summarize_state(state_path, state)
    if raw is not None:
        identity = summary["identity"]
        identity["canonicalJson"] = {"sha256": identity["sha256"], "bytes": len(canonical_bytes(state))}
        identity["file"] = {"sha256": sha256_hex(raw), "bytes": len(raw)}
    return {
        **summary,
        **deadlines,
        "nextAction": next_action(state),
        "validationAccounting": validation_accounting,
    }


def next_action(state: dict[str, Any]) -> dict[str, Any]:
    """Return a projected action validated against the closed action catalog."""

    projected = _next_action(state)
    action_type = projected.pop("type", "none")
    return build_action(action_type, **projected)


def _next_action(state: dict[str, Any]) -> dict[str, Any]:
    phase = state["phase"]
    if phase in TERMINAL_PHASES:
        return {"type": "none", "reason": f"run is {phase}"}
    if phase == "BLOCKED":
        blocker = state.get("blocker")
        if isinstance(blocker, dict) and blocker.get("recoveryRoute") in {"adopt-plan", "replan-task"}:
            return {
                "type": "adopt-plan",
                "reason": "frozen plan authority must be renewed",
                "blocker": blocker,
            }
        if isinstance(blocker, dict) and blocker.get("recoveryRoute") == "cancel-run":
            return {"type": "none", "reason": "run cancellation is already selected", "blocker": blocker}
        return {"type": "request-human-decision", "blocker": blocker}
    if phase == "WAITING_FOR_BUDGET_DECISION":
        return {"type": "record-budget-decision", "blocker": state.get("blocker")}
    if phase == "WAITING_FOR_EXTERNAL_ACTION":
        return {"type": "record-external-action-receipt", "externalAction": state.get("externalAction")}
    if phase == "AWAITING_AUTHORIZATION":
        return {"type": "request-execution-authorization"}
    if phase == "PLAN_ONLY":
        return {"type": "none", "reason": "plan-only workflow is non-executable"}
    if phase == "READY":
        return {"type": "start-execution"}
    if phase in EXECUTION_PHASES:
        return _execution_action(state)
    if phase == "FINAL_AUDIT":
        outcome = state.get("finalAuditOutcome")
        if has_current_workflow_semantics(state) and (
            not isinstance(outcome, dict) or outcome.get("verdict") != "ACCEPTED"
        ):
            return {
                "type": "final-audit-outcome",
                "verdicts": ["ACCEPTED", "REWORK", "CONTRACT_CHANGE", "BLOCKED"],
                "reason": "independent final-audit verdict is required",
            }
        return {"type": "finalize-run"}
    return {"type": "none", "reason": f"unsupported workflow phase: {phase}"}


def _execution_action(state: dict[str, Any]) -> dict[str, Any]:
    rework = rework_tasks(state)
    if rework:
        return {"type": "launch-tasks", "taskIds": rework, "reason": "start-remediation-attempt"}
    ready = ready_tasks(state)
    if ready:
        return {"type": "launch-tasks", "taskIds": ready}
    verifying = [
        task.get("id")
        for task in state.get("tasks", [])
        if task.get("status") == "VERIFYING" and isinstance(task.get("id"), str)
    ]
    if verifying:
        return {"type": "accept-task", "taskIds": verifying, "reason": "task-review-required"}
    active = active_tasks(state)
    if active:
        return {"type": "wait-for-active-tasks", "taskIds": active}
    required = [task for task in state.get("tasks", []) if task.get("required", True)]
    unresolved = [task for task in required if task.get("status") in {"BLOCKED", "CONTRACT_CHANGE"}]
    if unresolved:
        return {
            "type": "request-human-decision",
            "reason": "required-task-outcome-needs-resolution",
            "taskIds": [task.get("id") for task in unresolved],
            "outcomes": [
                {"taskId": task.get("id"), "status": task.get("status"), "blocker": task.get("blocker")}
                for task in unresolved
            ],
        }
    if any(task.get("status") != "ACCEPTED" for task in required):
        return {
            "type": "wait-for-task-outcome",
            "taskIds": [task.get("id") for task in required if task.get("status") != "ACCEPTED"],
        }
    return {"type": "run-final-audit"}
