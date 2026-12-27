"""Reconcile archived rounds of one running task with its complete native journal."""

from __future__ import annotations

from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.planning.task_compatibility import ACCEPTED_ARTIFACT_KEYS, validate_task_plan_compatibility_receipt
from agent_lifecycle.workflow.artifacts import package_root, require_artifact_identity, validate_attempt_history

_INVALID = "budget-attempt-measurements-unavailable"


def recorded_rework_rounds(state_path: Path, state: dict, task: dict, events: dict[str, dict]) -> int:
    """Count verified rounds, not attempt slots (which may already be occupied)."""
    validate_attempt_history(state_path, state, task)
    history = task.get("attemptHistory", [])
    root = package_root(state_path, state)
    task_id = task["id"]
    index = 0
    active = None
    epoch = None
    for event in _lineage(events, state, task):
        kind, payload = event["eventType"], event["payload"]
        if kind == "plan-adopted":
            if epoch is not None and active is None:
                raise LifecycleError(_INVALID, "Missing preserved start")
            epoch = _epoch(payload)
        elif kind == "task-started" and payload.get("taskId") == task_id:
            attempt = payload.get("attempt")
            if (
                active is not None
                or type(attempt) is not int
                or attempt < 1
                or (index and attempt <= history[index - 1]["attempt"])
            ):
                raise LifecycleError(_INVALID, "Ambiguous task start in rework history")
            active = attempt
        elif _is_rework(kind, payload, task_id):
            if index >= len(history) or history[index]["attempt"] != active or _epoch(history[index]) != epoch:
                raise LifecycleError(_INVALID, "Rework event differs from archived attempt")
            _require_evidence(root, kind, payload, history[index])
            active = None
            index += 1
    if index != len(history) or epoch != _epoch(state) or active != task["attempt"]:
        raise LifecycleError(_INVALID, "Incomplete rework history for the paused attempt")
    return index


def _epoch(record: dict) -> tuple[int, str]:
    revision, digest = record.get("planRevision"), record.get("planDigest")
    if type(revision) is not int or not isinstance(digest, str) or not digest:
        raise LifecycleError(_INVALID, "Missing plan identity in rework history")
    return revision, digest


def _lineage(events: dict[str, dict], state: dict, task: dict) -> list[dict]:
    task_id = task["id"]
    preserved = None
    lineage = []
    for event in reversed(events.values()):
        lineage.append(event)
        if event["eventType"] != "plan-adopted":
            continue
        payload = event["payload"]
        receipts = payload.get("taskCompatibilityReceipts", [])
        if not isinstance(receipts, list) or any(not isinstance(item, dict) for item in receipts):
            raise LifecycleError(_INVALID, "Invalid adoption history")
        matches = [item for item in receipts if item.get("taskId") == task_id]
        if not matches:
            if preserved is not None:
                _check_preserved(state, task, preserved, payload)
            elif task.get("planCompatibilityReceipt") is not None:
                raise LifecycleError(_INVALID, "Preserved task lacks its adoption link")
            return lineage[::-1]
        if (
            payload.get("preserveAcceptedCompatible") is not True
            or payload.get("resetTasks") is not True
            or len(matches) != 1
            or preserved is not None
            or _epoch(payload) != _epoch(state)
        ):
            raise LifecycleError(_INVALID, "Ambiguous preserved task history")
        preserved = matches[0]
    raise LifecycleError(_INVALID, "Current task history has no native adoption boundary")


def _check_preserved(state: dict, task: dict, link: dict, previous: dict) -> None:
    """Only a single preserved accepted attempt with archived proof is supported."""
    receipt = task.get("planCompatibilityReceipt")
    history = task.get("attemptHistory", [])
    if not isinstance(receipt, dict) or not history or receipt.get("receiptDigest") != link.get("receiptDigest"):
        raise LifecycleError(_INVALID, "Missing archived compatibility proof")
    entry = history[0]
    archived = {**task, "attempt": entry["attempt"], **{k: entry.get(k) for k in ACCEPTED_ARTIFACT_KEYS}}
    validation = validate_task_plan_compatibility_receipt(receipt, state=state, task=archived)
    prior = receipt.get("previousPlan")
    if (
        validation["status"] != "PASS"
        or not isinstance(prior, dict)
        or _epoch(prior) != _epoch(previous)
        or any(prior.get(k) != state.get(k) for k in ("runId", "packageId"))
    ):
        raise LifecycleError(_INVALID, "Invalid archived compatibility proof")


def _is_rework(kind: str, payload: dict, task_id: str) -> bool:
    if kind == "task-rework-requested":
        return payload.get("taskId") == task_id
    if kind != "final-audit-outcome-applied" or payload.get("verdict") != "REWORK":
        return False
    tasks = payload.get("taskIds")
    if (
        not tasks
        or not isinstance(tasks, list)
        or not all(isinstance(t, str) for t in tasks)
        or len(set(tasks)) != len(tasks)
    ):
        raise LifecycleError(_INVALID, "Invalid final rework scope")
    return task_id in tasks


def _require_evidence(root: Path, kind: str, payload: dict, entry: dict) -> None:
    if kind == "task-rework-requested":
        fields = ("attempt", "findingIds", "review", "implementationAuditReport")
        if canonical_digest({k: payload.get(k) for k in fields}) != canonical_digest({k: entry.get(k) for k in fields}):
            raise LifecycleError(_INVALID, "Task rework evidence differs from archive")
        return
    identity, selected = payload.get("finalAudit"), payload.get("findingIds")
    if not isinstance(identity, dict) or not isinstance(selected, list):
        raise LifecycleError(_INVALID, "Missing final rework evidence")
    audit = require_artifact_identity(root, identity, label="final rework audit")
    if (
        not all(isinstance(item, str) and item for item in selected)
        or len(set(selected)) != len(selected)
        or not isinstance(audit.get("findings"), list)
    ):
        raise LifecycleError(_INVALID, "Invalid final rework findings")
    if not _is_rework(kind, {**payload, "verdict": "REWORK"}, entry["taskId"]):
        raise LifecycleError(_INVALID, "Missing task in final rework")
    mapped = _map_findings(audit["findings"], selected, payload["taskIds"])
    if sorted(mapped[entry["taskId"]]) != entry["findingIds"]:
        raise LifecycleError(_INVALID, "Final rework findings differ from archive")


def _map_findings(findings: list, selected: list[str], tasks: list[str]) -> dict[str, list[str]]:
    mapped: dict[str, list[str]] = {task: [] for task in tasks}
    pending = set(selected)
    for finding in findings:
        if not isinstance(finding, dict) or finding.get("status") != "open" or finding.get("id") not in selected:
            continue
        targets = finding.get("taskIds", [finding.get("taskId")])
        if (
            finding["id"] not in pending
            or not isinstance(targets, list)
            or not targets
            or any(not isinstance(t, str) or t not in mapped for t in targets)
            or len(set(targets)) != len(targets)
        ):
            raise LifecycleError(_INVALID, "Invalid final rework assignment")
        pending.remove(finding["id"])
        for target in targets:
            mapped[target].append(finding["id"])
    if pending or not all(mapped.values()):
        raise LifecycleError(_INVALID, "Incomplete final rework assignments")
    return mapped
