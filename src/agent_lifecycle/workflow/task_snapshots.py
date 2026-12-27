"""Capture task products from the linked Git source held by the caller."""

from __future__ import annotations

from typing import Any

from agent_lifecycle.changesets.git_meta import LinkedGitSource
from agent_lifecycle.contracts import LifecycleError


def capture_linked_task_product(source: LinkedGitSource, writes: list[str]) -> dict[str, Any]:
    """Capture product bytes while the caller holds the authoritative linked source."""
    from agent_lifecycle.changesets.git import changed_path_inventory
    from agent_lifecycle.changesets.snapshot import capture_selected_task_change_set

    inventory = changed_path_inventory(source.root, base=source.baseline)
    evidence = capture_selected_task_change_set(
        source.root,
        source.baseline,
        writes,
        sorted(set(inventory.tracked) | set(inventory.untracked)),
        expected_root_identity=source.root_identity,
    )
    if inventory != changed_path_inventory(source.root, base=source.baseline):
        raise LifecycleError("task-snapshot-runtime-changed", "Source worktree changed during task capture")
    return evidence


def task_result_freshness_required(state: dict[str, Any]) -> bool:
    """Return whether state is bound to a complete adopted packet set."""

    packet_set = state.get("packetSet")
    return isinstance(packet_set, dict) and all(
        isinstance(packet_set.get(key), str) and packet_set[key]
        for key in ("manifestDigest", "packetSetHash", "planLockSha256")
    )
