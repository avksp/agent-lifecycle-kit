"""Observe disabled rework at plan replacement without applying a review outcome."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.authority_io import read_authority_bytes
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, load_json_object
from agent_lifecycle.contracts.review_verdict import open_blocking_finding_ids
from agent_lifecycle.workflow.artifacts import artifact_identity, artifact_path, require_artifact_identity
from agent_lifecycle.workflow.reviews import task_result_freshness_required, validate_task_outcome_review


def _observe(root: Path, state: dict[str, Any], task: dict[str, Any]) -> dict[str, Any] | None:
    if task.get("status") != "VERIFYING" or task.get("review") is not None:
        return None
    blocker = task.get("blocker")
    if isinstance(blocker, dict) and blocker.get("code") == "task-rework-recorded":
        return _recorded_rework(root, task, blocker)
    if state.get("budgets", {}).get("remediationMode", "off") != "off" or not task_result_freshness_required(state):
        return None
    path = artifact_path(task, "review", task["attempt"])
    try:
        raw = read_authority_bytes(root / path, root=root, max_bytes=MAX_JSON_INPUT_BYTES)
    except FileNotFoundError:
        return None
    review = load_json_object(raw, label="prior task review")
    if review.get("verdict") != "REWORK":
        return None
    result = require_artifact_identity(root, task["result"], label="prior task result")
    validate_task_outcome_review(state, task, review, result=result)
    blocking = open_blocking_finding_ids(review["findings"])
    if not blocking or "<unknown>" in blocking or len(set(blocking)) != len(blocking):
        raise LifecycleError("prior-rework-invalid", "Prior rework needs distinct blocking finding IDs")
    return {**artifact_identity(root, path, review), "findingIds": sorted(blocking)}


def _recorded_rework(root: Path, task: dict[str, Any], blocker: dict[str, Any]) -> dict[str, Any]:
    if (
        blocker.get("attempt") != task["attempt"]
        or blocker.get("taskId") != task["id"]
        or blocker.get("result") != task["result"]
    ):
        raise LifecycleError("prior-rework-invalid", "Recorded rework does not match the active attempt")
    require_artifact_identity(root, task["result"], label="recorded task result")
    require_artifact_identity(root, blocker["review"], label="recorded task review")
    if blocker["implementationAuditReport"] is not None:
        require_artifact_identity(root, blocker["implementationAuditReport"], label="recorded implementation audit")
    return {**blocker["review"], "findingIds": blocker["findingIds"]}


def retain_unapplied_rework(root: Path, state: dict[str, Any], tasks: list[dict[str, Any]]) -> set[str]:
    """Carry unresolved IDs into the successor while leaving original task status intact."""
    observed: set[str] = set()
    targets = {task["id"]: task for task in tasks}
    for old in state["priorSnapshots"][-1]["tasks"]:
        if old.get("status") == "ACCEPTED":
            continue
        pending = set(old.get("priorReworkFindingIds", []))
        observation = _observe(root, state, old)
        if observation is not None:
            old["unappliedRework"] = observation
            observed.add(observation["path"])
            pending.update(observation["findingIds"])
        if not pending:
            continue
        target = targets.get(old["id"])
        if target is None:
            raise LifecycleError("prior-rework-unresolved", "Replacement plan omits a task with unresolved rework")
        target["priorReworkFindingIds"] = sorted(pending)
        target["remediationFindingIds"] = sorted(pending.union(target.get("remediationFindingIds", [])))
    return observed
