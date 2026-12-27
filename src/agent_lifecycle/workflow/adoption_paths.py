"""Protect prior task outputs when adopting a new plan revision."""

from __future__ import annotations

from itertools import chain
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.workflow_state_authority import historical_snapshots
from agent_lifecycle.workflow.artifacts import artifact_path


def registered_outputs(state: dict[str, Any], root: Path) -> set[str]:
    paths: set[str] = set()
    for snapshot in chain((state,), historical_snapshots(state, root=root)):
        for task in snapshot.get("tasks", []):
            blocker = task.get("blocker")
            recorded = isinstance(blocker, dict) and blocker.get("code") == "task-rework-recorded"
            for attempt in chain((task,), task.get("attemptHistory", []), (blocker,) if recorded else ()):
                for role in ("result", "review", "implementationAuditReport", "unappliedRework"):
                    identity = attempt.get(role)
                    if isinstance(identity, dict) and isinstance(identity.get("path"), str):
                        paths.add(identity["path"])
    return paths


def require_available_revision_paths(retained: set[str], tasks: list[dict[str, Any]], limit: int) -> None:
    """Keep the existing skip-to-next-attempt behavior when a slot is available."""
    if not retained:
        return
    for task in tasks:
        if task.get("status") == "ACCEPTED":
            continue
        conflicts: set[str] = set()
        for attempt in range(1, limit + 1):
            outputs = {artifact_path(task, role, attempt) for role in ("result", "review")}
            if outputs.isdisjoint(retained):
                break
            conflicts.update(outputs & retained)
        else:
            raise LifecycleError(
                "plan-artifact-history-conflict",
                "All permitted attempts overlap retained outputs. Choose separate artifactPaths "
                "or a revision-specific artifactRoot before freezing the new plan.",
                {"taskId": task["id"], "paths": sorted(conflicts), "maxTaskAttempts": limit},
            )
