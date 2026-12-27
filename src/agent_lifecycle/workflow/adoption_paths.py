"""Protect prior task outputs when adopting a new plan revision."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from itertools import chain
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, sha256_hex
from agent_lifecycle.contracts.authority_io import resolve_authority_anchor
from agent_lifecycle.contracts.ownership_paths import (
    iter_compiler_output_paths,
    normalize_authority_path,
    output_path_exists,
)
from agent_lifecycle.contracts.workflow_state_authority import historical_snapshots, read_workflow_authority_with_bytes
from agent_lifecycle.contracts.workflow_storage_context import StorageOperation
from agent_lifecycle.workflow.artifacts import artifact_path, evidence_artifact_path

_MAX_NAMES = 4096
_MAX_BYTES = 1024 * 1024


def default_artifacts(manifest: dict[str, Any], task_id: str) -> dict[str, str]:
    artifact_root = manifest["package"]["artifactRoot"].rstrip("/")
    base = f"{artifact_root}/workflow/work/{task_id}/attempt-{{attempt}}"
    return {"result": f"{base}/task-result.json", "review": f"{base}/task-review.json"}


def _recorded(state: dict, root: Path, *, packets: bool = False) -> Iterator[str]:
    for snapshot in chain((state,), historical_snapshots(state, root=root)):
        index = snapshot.get("packetSet")
        if packets and isinstance(index, dict) and isinstance(index.get("path"), str):
            yield index["path"]
        for task in snapshot.get("tasks", []):
            packet = task.get("packet")
            if packets and isinstance(packet, dict) and isinstance(packet.get("path"), str):
                yield packet["path"]
            blocker = task.get("blocker")
            recorded = isinstance(blocker, dict) and blocker.get("code") == "task-rework-recorded"
            for attempt in chain((task,), task.get("attemptHistory", []), (blocker,) if recorded else ()):
                for role in ("result", "review", "implementationAuditReport", "unappliedRework"):
                    identity = attempt.get(role)
                    if isinstance(identity, dict) and isinstance(identity.get("path"), str):
                        yield identity["path"]


def registered_outputs(state: dict[str, Any], root: Path) -> set[str]:
    return set(_recorded(state, root))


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


def _targets(manifest: dict) -> Iterator[tuple[str, str]]:
    streams = manifest["workstreams"]
    if len(streams) >= _MAX_NAMES:
        raise LifecycleError("revision-output-limit", "Too many packet paths")
    for path in iter_compiler_output_paths(manifest):
        yield "packet", path
    for stream in streams:
        task = {"artifactPaths": stream.get("artifactPaths", default_artifacts(manifest, stream["id"]))}
        for role in ("result", "review"):
            yield role, artifact_path(task, role, 1)
    yield from _evidence_targets(manifest)


def _evidence_targets(manifest: dict) -> Iterator[tuple[str, str]]:
    assigned: set[str] = set()
    for task in manifest["workstreams"]:
        ids = task.get("evidenceIds", [])
        if not isinstance(ids, list) or not all(isinstance(key, str) for key in ids):
            raise LifecycleError("evidence-contract-invalid", "Expected task evidence IDs")
        assigned.update(ids)
        if len(assigned) > _MAX_NAMES:
            raise LifecycleError("revision-output-limit", "Too many evidence IDs")
    entries = manifest.get("acceptance", {}).get("evidence", [])
    if not isinstance(entries, list) or len(entries) > _MAX_NAMES:
        raise LifecycleError("revision-output-limit", "Expected a bounded evidence list")
    seen: set[str] = set()
    for entry in entries:
        key = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(key, str) or key in seen:
            raise LifecycleError("evidence-contract-invalid", "Expected unique evidence IDs")
        seen.add(key)
        if entry.get("required") is True:
            assigned.add(key)
        if key in assigned and entry.get("artifactPath"):
            yield "evidence", evidence_artifact_path(entry["artifactPath"], 1)
            assigned.remove(key)
    for key in sorted(assigned):
        yield "unassessed", key


def _bounded(items: Iterable[tuple[str, str]]) -> Iterator[tuple[str, str]]:
    size = 0
    for count, (kind, value) in enumerate(items, 1):
        size += len(value.encode("utf-8"))
        if count > _MAX_NAMES or size > _MAX_BYTES:
            raise LifecycleError("revision-output-limit", "Revision output inventory exceeds its limit")
        yield kind, value


def revision_outputs(manifest: dict, previous_state: str) -> dict:
    """Observe reset paths once. Only the native writers can authorize a write."""
    relative = normalize_authority_path(previous_state)
    root = Path.cwd()
    info = root.stat()
    path = root / relative
    with StorageOperation(root, state_path=path) as operation:
        state, raw = read_workflow_authority_with_bytes(path, root=root, operation=operation)
        if (
            resolve_authority_anchor(path, state.get("packageRoot", "."), root=root) != root
            or state.get("packageId") != manifest["package"]["id"]
            or type(state.get("planRevision")) is not int
            or state["planRevision"] >= manifest["planRevision"]
        ):
            raise LifecycleError("revision-output-mismatch", "Expected an earlier revision in this package")
        names = (("record", p) for p in _recorded(state, root, packets=True))
        retained = {p.casefold() for _, p in _bounded(names)}
        conflicts = []
        missing = []
        checked = 0
        for kind, name in _bounded(_targets(manifest)):
            operation.check()
            if kind == "unassessed":
                missing.append(name)
                continue
            exists = output_path_exists(root, name, (info.st_dev, info.st_ino))
            prior = name.casefold() in retained
            checked += 1
            if exists or prior:
                conflicts.append(dict(kind=kind, path=name, exists=exists, retained=prior))
        result = dict(
            authorityClaimed=False,
            candidateHash=canonical_digest(manifest),
            stateSha256=sha256_hex(raw),
            stateRevision=state["stateRevision"],
            attempt=1,
            checked=checked,
            conflicts=sorted(conflicts, key=lambda row: (row["kind"], row["path"])),
            unassessedEvidenceIds=missing,
        )
        if len(canonical_bytes(result)) > _MAX_BYTES:
            raise LifecycleError("revision-output-limit", "Revision output report exceeds its limit")
        operation.check()
        return result
