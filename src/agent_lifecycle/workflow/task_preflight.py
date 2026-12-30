"""Inspect managed task placement without starting an attempt or granting authority."""

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow.artifacts import package_root
from agent_lifecycle.workflow.evidence_forecast import forecast_outputs
from agent_lifecycle.workflow.plan_ownership import (
    _verified_inventory,
    check_protected_intake,
    validate_task_write_scope,
)
from agent_lifecycle.workflow.selectors import find_task
from agent_lifecycle.workflow.source_worktree import (
    _check_snapshot_plan,
    capture_task_product,
    hold_attempt_source_worktree,
)
from agent_lifecycle.workflow.state import load_state, require_git_meta_pins
from agent_lifecycle.workflow.task_snapshots import linked_product_paths, task_result_freshness_required
from agent_lifecycle.workflow.task_start import _launchable_task


def inspect_task_outputs(
    state_path: Path,
    task_id: str,
    *,
    extra_paths: list[str],
    review_path: str | None,
) -> dict[str, Any]:
    state = load_state(state_path)
    if not state.get("manifestPath") or not task_result_freshness_required(state):
        raise LifecycleError("task-preflight-unavailable", "An adopted managed task is required")
    root = package_root(state_path, state)
    task = find_task(state, task_id)
    plan = None
    linked = False
    if task["status"] == "RUNNING":
        require_git_meta_pins(task, root)
        attempt = task["attempt"]
        with hold_attempt_source_worktree(root, state, task) as source:
            if source is not None:
                plan = _check_snapshot_plan(root, state, task)
                linked = True
                with linked_product_paths(source) as paths:
                    validate_task_write_scope(
                        state, task, {}, changed_files=paths, include_plan_scope=True, repository_root=source.root
                    )
        if not linked:
            snapshot = capture_task_product(root, state, task, snapshot_path=state_path)
            validate_task_write_scope(
                state,
                task,
                {},
                changed_files=snapshot["allChangedFiles"],
                include_plan_scope=True,
                repository_root=root,
                state_path=state_path,
            )
    else:
        task, attempt = _launchable_task(state_path, state, task_id, state["sourceRevision"], None)
        check_protected_intake(root, state, task, attempt, state_path=state_path)
    manifest, _ = plan or _verified_inventory(root, state, state["packetSet"])
    forecast = forecast_outputs(
        root, manifest, task, attempt, extra_paths=extra_paths, review_path=review_path, linked=linked
    )
    return {
        "taskId": task_id,
        "attempt": attempt,
        "stateRevision": state["stateRevision"],
        "linked": linked,
        "forecast": forecast,
    }
