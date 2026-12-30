"""Forecast controller outputs. Only the real audit can grant runtime ownership."""

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.evidence_receipt_schemas import validate_expected_evidence
from agent_lifecycle.contracts.ownership_report import build_ownership_report_from_manifest
from agent_lifecycle.contracts.paths import normalize_repo_path
from agent_lifecycle.workflow.artifacts import artifact_path
from agent_lifecycle.workflow.audit_evidence import (
    _log_paths,
    _require_evidence_ids,
    _typed_descriptors,
    has_task_log_paths,
    has_typed_evidence,
)


def _evidence_outputs(
    manifest: dict[str, Any], task: dict[str, Any], attempt: int
) -> list[tuple[str, str, str | None]]:
    required = task.get("evidenceIds", [])
    if not isinstance(required, list) or any(not isinstance(key, str) for key in required):
        raise LifecycleError("evidence-contract-invalid", "task evidence IDs are invalid")
    acceptance = manifest.get("acceptance")
    entries = acceptance.get("evidence", []) if isinstance(acceptance, dict) else []
    typed = has_typed_evidence(entries)
    if typed or has_task_log_paths(entries, required):
        _require_evidence_ids(manifest, task, required)
        paths = _log_paths(entries, required, attempt)
        if typed:
            descriptors = _typed_descriptors(entries, required)
            for key in required:
                descriptor = validate_expected_evidence(descriptors[key].get("validation"))
                if descriptor["scope"] != "TASK":
                    raise LifecycleError("evidence-contract-invalid", "task receipt has final scope")
        return [(path, "receipt" if typed else "log", key) for path, key in paths.items()]
    return []


def forecast_outputs(
    root: Path,
    manifest: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
    *,
    extra_paths: list[str],
    review_path: str | None,
    linked: bool,
) -> dict[str, Any]:
    expected = artifact_path(task, "review", attempt)
    planned = normalize_repo_path(review_path) if review_path is not None else expected
    outputs: list[tuple[str, str, str | None]] = [(planned, "review", None)]
    outputs.extend(_evidence_outputs(manifest, task, attempt))
    outputs.extend((normalize_repo_path(path), "extra", None) for path in extra_paths)
    names = {path for path, _, _ in outputs}
    ownership = {}
    if not linked:
        report = build_ownership_report_from_manifest(manifest, sorted(names), managed=True, repository_root=root)
        ownership = {entry["path"]: entry for entry in report["entries"]}
    projected: list[dict[str, Any]] = []
    conflicts = []
    seen = {artifact_path(task, "result", attempt)}
    for path, role, key in outputs:
        item: dict[str, Any] = {"path": path, "role": role, "evidenceId": key}
        if path in seen:
            reason = "duplicate-output"
        elif role == "review" and planned != expected:
            reason = "review-path-mismatch"
        elif linked:
            reason = "controller-only"
        else:
            entry = ownership[path]
            item["category"] = entry["category"]
            if entry["category"] == "unowned" and role in ("review", "receipt"):
                reason = "requires-validation"
            elif entry["category"] == "workstream-owned" and task["id"] in entry["owners"] and role == "log":
                reason = "include-in-snapshot"
            else:
                reason = "scope-conflict"
        item["reason"] = reason
        seen.add(path)
        projected.append(item)
        if reason in ("scope-conflict", "review-path-mismatch", "duplicate-output"):
            conflicts.append(item)
    required = task.get("evidenceIds", [])
    mapped = {item["evidenceId"] for item in projected}
    return {
        "entries": projected,
        "conflicts": conflicts,
        "expectedReviewPath": expected,
        "unmappedEvidenceIds": [key for key in required if key not in mapped],
    }
