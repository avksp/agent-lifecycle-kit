"""Bind observed runtime artifacts to the active task without extending worker writes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.evidence_receipt_schemas import load_evidence_receipt_bytes
from agent_lifecycle.contracts.implementation_audit_validation import (
    IMPLEMENTATION_AUDIT_SCHEMA,
    validate_implementation_audit_report,
)
from agent_lifecycle.contracts.workflow_continuation_batch_schemas import is_sha256_digest
from agent_lifecycle.workflow.artifacts import (
    artifact_path,
    evidence_artifact_path,
    read_archived_receipt,
    read_attempt_history_at_root,
    recorded_rework_identity,
    require_artifact_identity,
)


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
    from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7

    if (
        state.get("schemaVersion") == WORKFLOW_STATE_V7
        and task.get("status") == "VERIFYING"
        and "sourceWorktreeBinding" not in task
        and all(isinstance(ref, dict) and "path" not in ref for ref in refs[:2])
    ):
        return verified_review_path(root, task, review_identity, candidates)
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
        if type(record.get("bytes")) is not int or record["bytes"] <= 0 or not is_sha256_digest(record.get("sha256")):
            return False
        hashes[name] = record["sha256"]
    planned = {item["id"] for item in manifest["workstreams"]}
    return hashes.keys() == planned and canonical_digest({"packets": hashes}) == index.get("packetSetHash")


def require_snapshot_packets(
    root: Path, state: dict[str, Any], task: dict[str, Any], manifest: dict[str, Any], *, adopted: bool
) -> dict[str, str]:
    """Bind the task set even for legacy records that retain only packet hashes."""

    package = manifest["package"]
    workstreams = manifest.get("workstreams")
    if (
        package.get("id") != state["packageId"]
        or manifest.get("status") != "FROZEN"
        or manifest.get("planRevision") != state["planRevision"]
        or not isinstance(package.get("artifactRoot"), str)
        or not package["artifactRoot"].rstrip("/")
        or not isinstance(workstreams, list)
        or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in workstreams)
    ):
        raise LifecycleError("task-snapshot-artifact-binding", "Invalid frozen task inventory")
    binding = state["packetSet"]
    indexed = adopted or bool({"path", "sha256", "bytes"}.intersection(binding))
    tasks = {item["id"]: item for item in state["tasks"]}
    planned = {item["id"]: item for item in workstreams}
    if len(tasks) != len(state["tasks"]) or len(planned) != len(workstreams) or tasks.keys() != planned.keys():
        raise LifecycleError("task-snapshot-artifact-binding", "Task set differs from the frozen plan")
    hashes = {}
    for name, owner in tasks.items():
        _check_snapshot_roles(manifest, owner, planned[name], indexed)
        packet = owner.get("packet")
        if not isinstance(packet, dict) or not is_sha256_digest(packet.get("sha256")):
            raise LifecycleError("task-snapshot-packet-mismatch", "Task packet digest is missing")
        hashes[name] = packet["sha256"]
    if canonical_digest({"packets": hashes}) != binding["packetSetHash"]:
        raise LifecycleError("task-snapshot-packet-mismatch", "Task packet set differs from the adopted plan")
    if indexed:
        _check_snapshot_index(root, state, task, manifest, tasks)
    return hashes


def _check_snapshot_roles(
    manifest: dict[str, Any], task: dict[str, Any], planned: dict[str, Any], indexed: bool
) -> None:
    from agent_lifecycle.workflow.adoption_paths import default_artifacts
    from agent_lifecycle.workflow.gates import _task_gates

    controls = manifest.get("controllerGates", {})
    gates = controls.get("gates", []) if isinstance(controls, dict) else None
    if not isinstance(gates, list) or any(
        not isinstance(gate, dict) or not isinstance(gate.get("appliesTo", []), list) for gate in gates
    ):
        raise LifecycleError("task-snapshot-artifact-binding", "Invalid frozen controller gates")
    paths = planned.get("artifactPaths")
    if paths is None and indexed:
        paths = default_artifacts(manifest, task["id"])
    if (
        task.get("writes", []) != planned.get("writes", [])
        or (paths is not None and task.get("artifactPaths") != paths)
        or (
            (indexed or "controllerGates" in manifest)
            and task.get("controllerGates", []) != _task_gates(gates, task["id"])
        )
    ):
        raise LifecycleError("task-snapshot-artifact-binding", "Task roles differ from the frozen plan")


def _check_snapshot_index(
    root: Path, state: dict[str, Any], task: dict[str, Any], manifest: dict[str, Any], tasks: dict[str, Any]
) -> None:
    binding = state["packetSet"]
    directory = manifest["package"]["artifactRoot"].rstrip("/") + "/workflow/task-packets"
    if (
        binding.get("path") != f"{directory}/index.json"
        or type(binding.get("bytes")) is not int
        or not binding.get("sha256")
    ):
        raise LifecycleError("task-snapshot-packet-mismatch", "Incomplete packet index binding")
    index = require_artifact_identity(root, binding, label="packet index")
    if (
        not _matches_index(state, manifest, index)
        or index.get("manifestDigest") != state["planDigest"]
        or index.get("packageId") != state["packageId"]
        or index.get("packetSetHash") != binding["packetSetHash"]
        or any(canonical_digest(tasks[r["taskId"]]["packet"]) != canonical_digest(r) for r in index["packets"])
    ):
        raise LifecycleError("task-snapshot-packet-mismatch", "Packet records differ from the adopted plan")
    packet = require_artifact_identity(root, task["packet"], label="task packet")
    plan = packet.get("plan")
    subject = packet.get("task")
    if (
        packet.get("schemaVersion") != "agent-task-packet.v1"
        or not isinstance(plan, dict)
        or not isinstance(subject, dict)
        or plan.get("planDigest") != state["planDigest"]
        or plan.get("packageId") != state["packageId"]
        or subject.get("id") != task["id"]
    ):
        raise LifecycleError("task-snapshot-packet-mismatch", "Active packet does not describe this task")


def verified_plan_runtime_paths(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    manifest: dict[str, Any],
    candidates: set[str],
    *,
    before_start: bool = False,
) -> set[str]:
    """Bind the active packet and index at intake and during running preflight."""
    from agent_lifecycle.compiler.task_packets import verified_packet_paths
    from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES
    from agent_lifecycle.contracts.paths import read_stable_repository_file

    include_active = before_start or task.get("status") == "RUNNING"
    siblings = [owner for owner in state["tasks"] if owner["id"] != task["id"]]
    if not candidates or (not siblings and not include_active) or "path" not in state["packetSet"]:
        return set()
    hashes = require_snapshot_packets(root, state, task, manifest, adopted=True)
    directory = manifest["package"]["artifactRoot"].rstrip("/") + "/workflow/task-packets"
    packets = {f"{directory}/{owner['id']}.task-packet.json" for owner in siblings}
    verified = verified_packet_paths(
        manifest,
        hashes,
        candidates if include_active else packets & candidates,
        read=lambda path: read_stable_repository_file(root, path, max_bytes=MAX_JSON_INPUT_BYTES),
    )
    for owner in siblings:
        if owner.get("status") == "ACCEPTED" and owner.get("planCompatibilityReceipt") is None:
            verified.update(_accepted_pair(root, state, owner, candidates, manifest))
    return verified


def observed_audit(report: object, manifest: dict, owner: dict, candidates: set[str]) -> dict | None:
    # Git can expose the receipts independently of the report that binds them.
    if not isinstance(report, dict):
        return None
    if report.get("path") in candidates or any(
        evidence_artifact_path(entry["artifactPath"], owner["attempt"]) in candidates
        for entry in manifest.get("acceptance", {}).get("evidence", [])
        if entry.get("id") in owner.get("evidenceIds", [])
        and isinstance(entry.get("validation"), dict)
        and isinstance(entry.get("artifactPath"), str)
    ):
        return report
    return None


def _accepted_pair(
    root: Path, state: dict[str, Any], owner: dict[str, Any], candidates: set[str], manifest: dict
) -> set[str]:
    attempt = owner.get("attempt")
    if type(attempt) is not int or attempt < 1:
        return set()
    paths = {role: artifact_path(owner, role, attempt) for role in ("result", "review")}
    audit = observed_audit(owner.get("implementationAuditReport"), manifest, owner, candidates)
    if audit and audit.get("path") in candidates:
        paths["audit"] = audit["path"]
    observed = set(paths.values()) & candidates
    if not observed and not audit:
        return set()
    common = {
        "runId": state["runId"],
        "taskId": owner["id"],
        "planDigest": state["planDigest"],
        "attempt": attempt,
        "taskPacketHash": owner["packet"]["sha256"],
    }
    for role in ("result", "review"):
        path = paths[role]
        ref = owner.get(role)
        if not isinstance(ref, dict) or ref.get("path") != path:
            return set()
        value = require_artifact_identity(root, ref, label=f"accepted task {role}")
        expected = {**common, "schemaVersion": f"agent-task-{role}.v2"}
        if role == "result":
            expected.update(sourceRevision=state["sourceRevision"])
        else:
            expected.update(resultHash=owner["result"]["sha256"], verdict="ACCEPTED")
            _require_review_metadata(ref, value)
        if type(value.get("attempt")) is not int or any(value.get(key) != v for key, v in expected.items()):
            raise LifecycleError("runtime-binding-mismatch", "Accepted artifacts differ from the frozen task")
    if audit:
        report = require_artifact_identity(root, audit, label="accepted task audit")
        _require_stored_audit(state, owner, report, audit)
        _require_audit_metadata(audit, report)
        _require_audit_subject(report, owner, owner["review"])
        observed.update(candidates & _verified_attempt_evidence(root, manifest, owner, attempt, report))
    return observed


def _require_review_metadata(ref: dict[str, Any], value: dict[str, Any]) -> None:
    reviewer = value.get("reviewer")
    if not isinstance(reviewer, dict) or reviewer.get("independent") is not True:
        raise LifecycleError("runtime-binding-mismatch", "Missing independent reviewer")
    expected = {
        "verdict": "ACCEPTED",
        "reviewId": value.get("reviewId"),
        "reviewer": reviewer.get("id"),
        "surface": reviewer.get("surface"),
        "reviewerRunId": reviewer.get("runId"),
    }
    if any(not isinstance(v, str) or not v or ref.get(k) != v for k, v in expected.items()):
        raise LifecycleError("runtime-binding-mismatch", "Accepted task review identity differs")


def _require_audit_metadata(ref: dict[str, Any], report: dict[str, Any]) -> None:
    fields = ("taskId", "attempt", "verdict", "auditor")
    if (
        report.get("verdict") != "ACCEPTED"
        or type(report.get("attempt")) is not int
        or type(report.get("planRevision")) is not int
        or type(ref.get("attempt")) is not int
        or ref.get("independentEvidenceIds") != report.get("independentEvidenceIds", [])
        or any(ref.get(key) != report.get(key) for key in fields)
    ):
        raise LifecycleError("runtime-binding-mismatch", "Accepted task audit identity differs")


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
    _require_audit_subject(report, task, review)
    path = identity["path"]
    observed = {entry["path"] for entry in entries} - {path}
    audited = report["result"].get("changedFiles")
    if not isinstance(audited, list) or not all(isinstance(name, str) for name in audited):
        raise LifecycleError("runtime-binding-mismatch", "Missing audit inventory")
    if len(audited) != len(observed) or set(audited) != observed:
        raise LifecycleError("runtime-binding-mismatch", "Changed files differ from the implementation audit")
    return {path}


def _require_audit_subject(report: dict[str, Any], task: dict[str, Any], review: dict[str, Any] | None) -> None:
    for key, expected in (("review", review), ("result", task.get("result"))):
        item = report.get(key)
        if not isinstance(item, dict) or not isinstance(expected, dict):
            raise LifecycleError("runtime-binding-mismatch", "Missing audit subject")
        if any(item.get(field) != expected[field] for field in ("path", "sha256", "bytes")):
            raise LifecycleError("runtime-binding-mismatch", "Current task differs from the implementation audit")


def _require_stored_audit(
    state: dict[str, Any], task: dict[str, Any], report: dict[str, Any], identity: dict[str, Any]
) -> None:
    check = validate_implementation_audit_report(report, state=state, task=task)
    if (
        check["status"] != "PASS"
        or identity.get("validation") != {"status": "PASS", "validationDigest": check["validationDigest"]}
        or identity.get("reportDigest") != report["reportDigest"]
    ):
        raise LifecycleError("runtime-binding-mismatch", "Archived audit validation differs")


def verified_prior_audit(root: Path, snapshot: dict, prior: dict, identity: dict, manifest: dict) -> set[str]:
    """Check a retained refusal against its own revision without admitting the current result."""
    blocker = prior["blocker"]
    review = prior.get("unappliedRework")
    if (
        blocker.get("code") != "task-rework-recorded"
        or not review
        or recorded_rework_identity(prior, blocker) != review
        or identity.get("taskId") != prior["id"]
        or identity.get("attempt") != prior["attempt"]
    ):
        raise LifecycleError("runtime-binding-mismatch", "Archived refusal does not match the recorded task")
    report = require_artifact_identity(root, identity, label="archived implementation audit")
    if (
        report.get("schemaVersion") != IMPLEMENTATION_AUDIT_SCHEMA
        or report.get("verdict") != identity.get("verdict")
        or (
            report.get("verdict") != "REWORK"
            and require_artifact_identity(root, review, label="archived task review").get("verdict") != "REWORK"
        )
    ):
        raise LifecycleError("runtime-binding-mismatch", "Archived audit differs from the retained refusal")
    _require_stored_audit(snapshot, prior, report, identity)
    _require_audit_subject(report, prior, review)
    evidence = _verified_attempt_evidence(root, manifest, prior, prior["attempt"], report)
    return {identity["path"]} | evidence


def verified_attempt_paths(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    manifest: dict[str, Any],
) -> set[str]:
    """Classify retained attempts of this task only, without replaying their decisions."""
    verified: set[str] = set()
    for entry, result, review, report in read_attempt_history_at_root(root, state, task):
        attempt = entry["attempt"]
        if attempt >= task["attempt"]:
            continue
        for role, value in (("result", result), ("review", review)):
            if (
                entry[role]["path"] != artifact_path(task, role, attempt)
                or any(value.get(key) != entry[key] for key in ("attempt", "runId", "taskId", "planDigest"))
                or value.get("taskPacketHash") != task["packet"]["sha256"]
            ):
                raise LifecycleError("runtime-binding-mismatch", "Archived attempt does not match its task packet")
        if (
            result.get("sourceRevision") != entry["sourceRevision"]
            or review.get("resultHash") != entry["result"]["sha256"]
        ):
            raise LifecycleError("runtime-binding-mismatch", "Archived attempt result differs from its review")
        verified.update((entry["result"]["path"], entry["review"]["path"]))
        if report is None or report.get("schemaVersion") != IMPLEMENTATION_AUDIT_SCHEMA:
            continue
        identity = entry["implementationAuditReport"]
        _require_stored_audit(state, {"id": task["id"], "attempt": attempt}, report, identity)
        _require_audit_subject(report, entry, entry["review"])
        verified.add(identity["path"])
        verified.update(_verified_attempt_evidence(root, manifest, task, attempt, report))
    return verified


def _verified_attempt_evidence(
    root: Path,
    manifest: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
    report: dict[str, Any],
) -> set[str]:
    """Recognize archived receipt bytes, never satisfy the current evidence gate."""
    entries = manifest.get("acceptance", {}).get("evidence", [])
    verified: set[str] = set()
    evidence = report.get("evidence")
    supplied = evidence.get("suppliedEvidence") if isinstance(evidence, dict) else None
    if not isinstance(supplied, list):
        return verified
    for item in supplied:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        path = item.get("path")
        key = item.get("evidenceId")
        if item.get("validationStatus") != "PASS" or key not in task.get("evidenceIds", []):
            continue
        matching = [e for e in entries if e.get("id") == key and isinstance(e.get("validation"), dict)]
        if len(matching) != 1 or path != evidence_artifact_path(matching[0].get("artifactPath"), attempt):
            continue
        receipt = load_evidence_receipt_bytes(read_archived_receipt(root, item))
        _require_receipt_binding(receipt, item, report)
        verified.add(path)
    return verified


def _require_receipt_binding(receipt: dict[str, Any], item: dict[str, Any], report: dict[str, Any]) -> None:
    subject = receipt["subject"]
    snapshot = report["result"].get("changeSetEvidence")
    binding = {
        "taskId": report["taskId"],
        "attempt": report["attempt"],
        "resultDigest": report["result"]["sha256"],
        "snapshotHash": snapshot.get("snapshotHash") if isinstance(snapshot, dict) else None,
    }
    if (
        receipt["evidenceId"] != item["evidenceId"]
        or receipt["receiptDigest"] != item.get("receiptDigest")
        or subject["scope"] != "TASK"
        or subject["taskBindings"] != [binding]
        or any(
            subject[key] != report[key]
            for key in ("runId", "packageId", "planDigest", "planRevision", "sourceRevision")
        )
    ):
        raise LifecycleError("runtime-binding-mismatch", "Historical receipt differs from the archived task")
