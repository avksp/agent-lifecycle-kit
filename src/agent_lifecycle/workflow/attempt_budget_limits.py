"""Shared attempt limits and measurement checks. These checks never grant additional work."""

from __future__ import annotations

from typing import Any, NamedTuple

from agent_lifecycle.accounting.contracts import MAX_INTEGER
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7

USAGE_CAPS = (
    ("billableTokens", "maxBillableTokens"),
    ("invocations", "maxInvocations"),
    ("wallSeconds", "maxWallSeconds"),
)
CAP_FIELDS = (*(field for _, field in USAGE_CAPS), "maxReworkRounds")


def validate_attempt_limits(limits: dict, *, partial: bool = False) -> None:
    """A proposal replaces a nonempty subset of the four absolute limits."""
    if type(limits) is dict and limits and (partial or len(limits) == len(CAP_FIELDS)):
        for field, value in limits.items():
            minimum = 0 if field == "maxReworkRounds" else 1
            if field not in CAP_FIELDS or type(value) is not int or not minimum <= value <= MAX_INTEGER:
                break
        else:
            return
    if partial:
        raise LifecycleError("invalid-cap-deltas", "cap deltas must be a nonempty object with supported integer caps")
    raise LifecycleError("budget-attempt-limits-invalid", "Attempt requires all four bounded integer caps")


class AttemptLimits(NamedTuple):
    """Immutable absolute values for comparison only. No authority to apply or spend."""

    maxBillableTokens: int
    maxInvocations: int
    maxWallSeconds: int
    maxReworkRounds: int

    @classmethod
    def from_dict(cls, limits: dict) -> AttemptLimits:
        validate_attempt_limits(limits)
        return cls(**limits)

    def amended(self, changes: dict, *, wall_ceiling: int, rework_ceiling: int) -> AttemptLimits:
        validate_attempt_limits(changes, partial=True)
        updated = self._replace(**changes)
        if updated == self or updated.maxWallSeconds > wall_ceiling or updated.maxReworkRounds > rework_ceiling:
            raise LifecycleError(
                "active-budget-amendment-invalid",
                "Expected changed limits within the frozen clock and task attempt budget",
            )
        return updated


def cap_status(value: Any, limit: Any) -> str:
    if type(limit) is not int or limit < 0:
        return "FAIL"
    if value is None:
        return "UNAVAILABLE"
    return "PASS" if type(value) is int and 0 <= value <= limit else "FAIL"


def _measurement(value: Any, field: str) -> int:
    if type(value) is not int or not 0 <= value <= MAX_INTEGER:
        raise LifecycleError("budget-attempt-measurement-invalid", "Expected a bounded measurement", {"field": field})
    return value


def require_file_budget_route(state: dict, task: dict) -> None:
    """A file-only transition cannot update an acknowledged SQLite projection."""
    if state["schemaVersion"] == WORKFLOW_STATE_V7 and ("budgetDecisionApplied" in task or "budgetDecision" in task):
        raise LifecycleError("budget-cap-enforcement-unavailable", "Resumed budget transitions require a pinned writer")


def cumulative_bounds(prior: dict[str, int], usage: object) -> dict[str, int]:
    """Preserve known lower bounds across cumulative observations of the same attempt."""
    if not isinstance(usage, dict):
        raise LifecycleError("budget-attempt-measurement-invalid", "Expected cumulative usage")
    bounds = dict(prior)
    for metric, _ in USAGE_CAPS:
        if usage.get(metric) is None:
            continue
        value = _measurement(usage[metric], metric)
        if metric in prior and value < prior[metric]:
            raise LifecycleError(
                "budget-attempt-measurement-invalid", "Cumulative attempt counter decreased", {"field": metric}
            )
        bounds[metric] = value
    return bounds


def evaluate_attempt_limits(
    limits: dict[str, int],
    usage: dict[str, Any],
    *,
    rework_rounds: int,
    elapsed_wall_seconds: int,
    local_invocations: int | None = None,
    local_tokens: int | None = None,
) -> dict[str, Any]:
    """Compare cumulative counters. Local lower bounds can prove an overrun even without provider data."""
    validate_attempt_limits(limits)
    if type(usage) is not dict:
        raise LifecycleError("budget-attempt-measurement-invalid", "Expected usage counters")
    lower = {"wallSeconds": _measurement(elapsed_wall_seconds, "elapsedWallSeconds")}
    if local_tokens is not None:
        lower["billableTokens"] = _measurement(local_tokens, "localTokens")
    if local_invocations is not None:
        lower["invocations"] = _measurement(local_invocations, "localInvocations")
    checks = []
    missing = []
    for metric, field in USAGE_CAPS:
        value = usage.get(metric)
        if value is None:
            missing.append(metric)
            value = lower.get(metric)
        else:
            value = max(_measurement(value, metric), lower.get(metric, 0))
        status = cap_status(value, limits[field])
        if metric in missing and status == "PASS":
            status = "UNAVAILABLE"
        checks.append({"id": field, "value": value, "limit": limits[field], "status": status})
    rounds = _measurement(rework_rounds, "reworkRounds")
    cap = limits["maxReworkRounds"]
    checks.append({"id": "maxReworkRounds", "value": rounds, "limit": cap, "status": cap_status(rounds, cap)})
    failed = any(item["status"] == "FAIL" for item in checks)
    return {
        "status": "FAIL" if failed else "UNAVAILABLE" if missing else "PASS",
        "checks": checks,
        "missingProviderMetrics": missing,
    }
