"""Bind observed runtime artifacts to the active task without extending worker writes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.implementation_audit_validation import IMPLEMENTATION_AUDIT_SCHEMA
from agent_lifecycle.workflow.artifacts import artifact_path, require_artifact_identity


def verified_runtime_paths(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    candidates: set[str],
    manifest: dict[str, Any],
    *,
    review_identity: dict[str, Any] | None = None,
) -> set[str]:
    refs = (state.get("packetSet"), task.get("packet"), task.get("result"))
    if not candidates or not state.get("planDigest") or not state.get("packetSet"):
        return set()
    if not all(isinstance(ref, dict) and isinstance(ref.get("path"), str) for ref in refs):
        return set()
    paths = {ref["path"] for ref in refs if isinstance(ref, dict)}
    review = verified_review_path(root, task, review_identity, candidates)
    if len(paths) != 3 or (not review and paths.isdisjoint(candidates)):
        return set()
    index = require_artifact_identity(root, state["packetSet"], label="packet index")
    packet = require_artifact_identity(root, task["packet"], label="task packet")
    result = require_artifact_identity(root, task["result"], label="task result")
    if not _matches_index(state, manifest, index) or not _matches_task(state, task, index, packet, result):
        raise LifecycleError("runtime-binding-mismatch", "Runtime files differ from the adopted task")
    return (paths & candidates) | review


def _matches_task(
    state: dict[str, Any], task: dict[str, Any], index: dict[str, Any], packet: dict[str, Any], result: dict[str, Any]
) -> bool:
    plan = packet.get("plan")
    subject = packet.get("task")
    records = index.get("packets")
    if not isinstance(plan, dict) or not isinstance(subject, dict) or not isinstance(records, list):
        return False
    if type(task.get("attempt")) is not int or type(result.get("attempt")) is not int:
        return False
    binding = state["packetSet"]
    return (
        packet.get("schemaVersion") == "agent-task-packet.v1"
        and result.get("schemaVersion") == "agent-task-result.v2"
        and result.get("sourceRevision") == state.get("sourceRevision")
        and index.get("manifestDigest") == binding.get("manifestDigest") == state["planDigest"]
        and index.get("packageId") == plan.get("packageId") == state.get("packageId")
        and bool(binding.get("packetSetHash"))
        and index.get("packetSetHash") == binding["packetSetHash"]
        and task["result"]["path"] == artifact_path(task, "result", task["attempt"])
        and task["packet"] in records
        and subject.get("id") == task["packet"].get("taskId") == task.get("id") == result.get("taskId")
        and plan.get("planDigest") == result.get("planDigest") == state["planDigest"]
        and result.get("runId") == state.get("runId")
        and result.get("attempt") == task.get("attempt")
        and result.get("taskPacketHash") == task["packet"]["sha256"]
    )


def _matches_index(state: dict[str, Any], manifest: dict[str, Any], index: dict[str, Any]) -> bool:
    directory = manifest["package"]["artifactRoot"].rstrip("/") + "/workflow/task-packets"
    if index.get("outputDirectory") != directory or state["packetSet"]["path"] != f"{directory}/index.json":
        return False
    records = index.get("packets")
    if (
        not isinstance(records, list)
        or type(index.get("packetCount")) is not int
        or index["packetCount"] != len(records)
    ):
        return False
    hashes = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("taskId"), str):
            return False
        name = record["taskId"]
        if name in hashes or record.get("path") != f"{directory}/{name}.task-packet.json":
            return False
        hashes[name] = record.get("sha256")
    planned = {item["id"] for item in manifest["workstreams"]}
    return hashes.keys() == planned and canonical_digest({"packets": hashes}) == index.get("packetSetHash")


def verified_review_path(
    root: Path,
    task: dict[str, Any],
    identity: dict[str, Any] | None,
    candidates: set[str],
) -> set[str]:
    if identity is None:
        return set()

    path = identity.get("path")
    if not isinstance(path, str) or path not in candidates:
        return set()

    expected = artifact_path(task, "review", task["attempt"])
    if path != expected:
        raise LifecycleError(
            "runtime-binding-mismatch",
            f"task review artifact {path!r} does not match expected path {expected!r}",
        )

    require_artifact_identity(root, identity, label="task review")
    return {path}


def verified_audit_path(
    root: Path,
    task: dict[str, Any],
    identity: dict[str, Any],
    review: dict[str, Any] | None,
    entries: list[dict[str, Any]],
) -> set[str]:
    """Only the accepted report itself may be new since the audit."""
    report = require_artifact_identity(root, identity, label="implementation audit")
    if report.get("schemaVersion") != IMPLEMENTATION_AUDIT_SCHEMA:
        return set()
    for key, expected in (("review", review), ("result", task.get("result"))):
        item = report.get(key)
        if not isinstance(item, dict) or not isinstance(expected, dict):
            raise LifecycleError("runtime-binding-mismatch", "Missing audit subject")
        if any(item.get(field) != expected[field] for field in ("path", "sha256", "bytes")):
            raise LifecycleError("runtime-binding-mismatch", "Current task differs from the implementation audit")
    path = identity["path"]
    observed = {entry["path"] for entry in entries} - {path}
    audited = report["result"].get("changedFiles")
    if not isinstance(audited, list) or not all(isinstance(name, str) for name in audited):
        raise LifecycleError("runtime-binding-mismatch", "Missing audit inventory")
    if len(audited) != len(observed) or set(audited) != observed:
        raise LifecycleError("runtime-binding-mismatch", "Changed files differ from the implementation audit")
    return {path}
