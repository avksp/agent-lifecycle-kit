"""Validate typed evidence against current task bytes and frozen expectations."""

from __future__ import annotations

import os
import stat
import subprocess
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple
from typing import cast as _validated_cast

from agent_lifecycle.changesets import require_current_task_change_set
from agent_lifecycle.changesets.git_io import run_bounded_command
from agent_lifecycle.changesets.git_meta import LinkedGitSource
from agent_lifecycle.changesets.snapshot import (
    capture_release_change_set,
    capture_task_change_set,
    read_bound_product_entry,
)
from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object
from agent_lifecycle.contracts.canonical import sha256_hex
from agent_lifecycle.contracts.evidence_receipt_schemas import (
    classify_evidence_candidate,
    load_evidence_receipt_bytes,
    validate_expected_evidence,
)
from agent_lifecycle.contracts.evidence_receipt_schemas import (
    require_evidence_command_inventory as _validate_command_inventory,
)
from agent_lifecycle.contracts.paths import normalize_repo_path, read_stable_repository_file
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7
from agent_lifecycle.quality.validation_ladder import require_release_full_validation_receipt
from agent_lifecycle.workflow.artifacts import artifact_identity, evidence_artifact_path, require_artifact_identity
from agent_lifecycle.workflow.source_worktree import (
    capture_attempt_product,
    hold_attempt_source_worktree,
    require_release_receipt_destination,
    verified_release_paths,
)


def has_typed_evidence(entries: Any) -> bool:
    return isinstance(entries, list) and any(
        isinstance(item, dict) and isinstance(item.get("validation"), dict) for item in entries
    )


def _require_evidence_ids(manifest: dict[str, Any], task: dict[str, Any], required: list[str]) -> None:
    workstreams = manifest.get("workstreams")
    if isinstance(workstreams, list):
        owners = [item for item in workstreams if isinstance(item, dict) and item.get("id") == task.get("id")]
        if len(owners) != 1 or owners[0].get("evidenceIds") != required:
            raise LifecycleError("evidence-contract-invalid", "task evidence IDs differ from the frozen plan")


def _typed_descriptors(entries: list[Any], required: list[str]) -> dict[str, dict[str, Any]]:
    descriptor_by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise LifecycleError("evidence-contract-invalid", "plan evidence entry is invalid")
        evidence_id = entry["id"]
        if evidence_id in descriptor_by_id:
            raise LifecycleError("evidence-id-duplicate", "plan evidence ID is duplicated")
        descriptor_by_id[evidence_id] = entry
    if len(set(required)) != len(required):
        raise LifecycleError("evidence-id-duplicate", "task evidence ID is duplicated")
    return descriptor_by_id


def has_task_log_paths(entries: Any, required: list[str]) -> bool:
    """Only tasks declaring log paths opt into exact path coverage."""
    return isinstance(entries, list) and any(
        isinstance(item, dict) and item.get("id") in required and "artifactPath" in item for item in entries
    )


def _log_paths(entries: list[Any], required: list[str], attempt: Any) -> dict[str, str]:
    paths: dict[str, str] = {}
    if len(set(required)) != len(required):
        raise LifecycleError("evidence-id-duplicate", "task evidence ID is duplicated")
    for item in entries:
        if not isinstance(item, dict) or item.get("id") not in required:
            continue
        key = item["id"]
        path = evidence_artifact_path(item.get("artifactPath"), attempt)
        rel = normalize_repo_path(path, label="evidence log")
        if key in paths.values() or rel in paths:
            raise LifecycleError("evidence-id-duplicate", "required log ID or path is duplicated")
        paths[rel] = key
    if len(paths) != len(required):
        raise LifecycleError("evidence-contract-invalid", "missing required log descriptor")
    return paths


def _validate_task_logs(
    root: Path, task: dict[str, Any], required: list[str], entries: Any, evidence_paths: list[str]
) -> dict[str, Any]:
    expected = _log_paths(entries, required, task.get("attempt")) if has_task_log_paths(entries, required) else {}
    seen: set[str] = set()
    supplied = []
    for path in evidence_paths:
        rel = normalize_repo_path(path, label="evidence")
        if expected and rel not in expected:
            raise LifecycleError("evidence-contract-invalid", "log path is not required by this task attempt")
        value = read_json_object(root / rel, label="evidence")
        if expected:
            key = expected[rel]
            if key in seen:
                raise LifecycleError("evidence-id-duplicate", "task log is duplicated")
            if value.get("evidenceId", key) != key or value.get("taskId", task.get("id")) != task.get("id"):
                raise LifecycleError("evidence-subject-mismatch", "log identity does not match task evidence")
            if "attempt" in value and (type(value["attempt"]) is not int or value["attempt"] != task.get("attempt")):
                raise LifecycleError("evidence-subject-mismatch", "log attempt differs from current attempt")
            seen.add(key)
        supplied.append(artifact_identity(root, rel, value))
    missing = [key for key in required if key not in seen] if expected or not supplied else []
    return {"requiredEvidenceIds": required, "suppliedEvidence": supplied, "missingEvidenceIds": missing}


def validate_task_evidence_paths(
    root: Path,
    manifest: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    result_identity: dict[str, Any],
    snapshot: dict[str, Any] | None,
    evidence_paths: list[str],
    *,
    execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check log coverage and bind typed receipts to the current task subject."""
    required = task.get("evidenceIds", [])
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
        raise LifecycleError("evidence-contract-invalid", "task evidence IDs are invalid")
    acceptance = manifest.get("acceptance")
    entries = acceptance.get("evidence", []) if isinstance(acceptance, dict) else []
    typed = has_typed_evidence(entries)
    if typed or has_task_log_paths(entries, required):
        _require_evidence_ids(manifest, task, required)
    if not typed:
        return _validate_task_logs(root, task, required, entries, evidence_paths)
    descriptor_by_id = _typed_descriptors(entries, required)
    if snapshot is None or not isinstance(snapshot.get("snapshotHash"), str):
        raise LifecycleError("evidence-subject-mismatch", "current task snapshot is unavailable")
    with hold_attempt_source_worktree(root, state, task) as source:
        return _validate_typed_task_evidence(
            root,
            manifest,
            execution if execution is not None else state,
            task,
            result_identity,
            snapshot,
            evidence_paths,
            required,
            descriptor_by_id,
            source,
        )


def _validate_typed_task_evidence(
    root: Path,
    manifest: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    result_identity: dict[str, Any],
    snapshot: dict[str, Any],
    evidence_paths: list[str],
    required: list[str],
    descriptor_by_id: dict[str, dict[str, Any]],
    source: LinkedGitSource | None,
) -> dict[str, Any]:
    seen: set[str] = set()
    supplied = []
    for path in evidence_paths:
        rel = normalize_repo_path(path, label="evidence")
        raw = read_stable_repository_file(root, rel, max_bytes=262_144, label="evidence receipt")
        receipt = load_evidence_receipt_bytes(raw)
        evidence_id = receipt["evidenceId"]
        if evidence_id in seen:
            raise LifecycleError("evidence-id-duplicate", "receipt evidence ID is duplicated")
        seen.add(evidence_id)
        entry = descriptor_by_id.get(evidence_id)
        if (
            evidence_id not in required
            or entry is None
            or rel != evidence_artifact_path(entry.get("artifactPath"), task.get("attempt"))
        ):
            raise LifecycleError("evidence-contract-invalid", "receipt path or ID is not required by the task")
        descriptor = validate_expected_evidence(entry.get("validation"))
        if descriptor["scope"] != "TASK":
            raise LifecycleError("evidence-contract-invalid", "task receipt has final scope")
        _validate_command_inventory(manifest, descriptor)
        subject = _expected_task_evidence_subject(
            root, state, task, result_identity, snapshot, descriptor, source=source
        )
        candidate = classify_evidence_candidate(
            receipt, descriptor=descriptor, evidence_id=evidence_id, expected_subject=subject
        )
        if candidate["status"] != "DATA_CANDIDATE":
            raise LifecycleError("evidence-provenance-unsupported", "required producer guarantee is unsupported")
        _validate_evidence_references(root, receipt, descriptor=descriptor)
        supplied.append(
            {
                "path": rel,
                "sha256": sha256_hex(raw),
                "bytes": len(raw),
                "evidenceId": evidence_id,
                "receiptDigest": receipt["receiptDigest"],
                "validationStatus": "PASS",
            }
        )
    return {
        "requiredEvidenceIds": required,
        "suppliedEvidence": supplied,
        "missingEvidenceIds": sorted(set(required) - seen),
    }


def _expected_task_evidence_subject(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    result_identity: dict[str, Any],
    snapshot: dict[str, Any],
    descriptor: dict[str, Any],
    *,
    source: LinkedGitSource | None = None,
) -> dict[str, Any]:
    product = (
        _BoundEvidenceProduct(source, {item["path"]: item for item in snapshot["entries"]})
        if source is not None
        else None
    )
    components = [
        _current_evidence_component(root, item, snapshot["changedFiles"], product=product)
        for item in descriptor["components"]
    ]
    return {
        "packageId": state["packageId"],
        "runId": state["runId"],
        "planRevision": state["planRevision"],
        "planDigest": state["planDigest"],
        "sourceRevision": state["sourceRevision"],
        "scope": "TASK",
        "taskBindings": [
            {
                "taskId": task["id"],
                "attempt": task["attempt"],
                "resultDigest": result_identity["sha256"],
                "snapshotHash": snapshot["snapshotHash"],
            }
        ],
        "components": sorted(components, key=lambda item: item["id"]),
    }


class _BoundEvidenceProduct(NamedTuple):
    source: LinkedGitSource
    snapshot_entries: dict[str, dict[str, Any]]

    def read(self, path: str, *, contained_symlinks: bool = False) -> dict[str, Any]:
        entry = read_bound_product_entry(
            self.source.root,
            path,
            self.source.root_identity,
            contained_symlinks=contained_symlinks,
        )
        pinned = self.snapshot_entries.get(path)
        if pinned is not None and pinned != {"path": path, **entry}:
            raise LifecycleError("evidence-subject-mismatch", "Evidence product file differs from its pinned snapshot")
        return entry


def _tracked_evidence_paths(root: Path, *, linked: bool) -> set[str]:
    try:
        if linked:
            command = run_bounded_command(
                ["git", "--git-dir=.git", "--work-tree=.", "ls-files", "-z", "--cached"],
                cwd=root,
                max_stdout_bytes=8_388_608,
                timeout_seconds=20,
                isolate_git_environment=True,
            )
        else:
            command = subprocess.run(
                ["git", "ls-files", "-z", "--cached"], cwd=root, capture_output=True, check=False, timeout=20
            )
        tracked = {item.decode("utf-8") for item in command.stdout.split(b"\0") if item}
    except (OSError, LifecycleError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise LifecycleError("evidence-subject-mismatch", "tracked source inventory is unavailable") from exc
    if command.returncode or len(command.stdout) > 8_388_608:
        raise LifecycleError("evidence-subject-mismatch", "tracked source inventory is unavailable")
    return tracked


def _current_evidence_component(
    root: Path,
    descriptor: dict[str, Any],
    changed: list[str],
    *,
    product: _BoundEvidenceProduct | None = None,
) -> dict[str, Any]:
    component_root = descriptor["repositoryPath"]
    tracked = _tracked_evidence_paths(
        product.source.root if product is not None else root,
        linked=product is not None,
    )
    paths = sorted(
        path
        for path in tracked.union(changed)
        if component_root == "." or path == component_root or path.startswith(component_root + "/")
    )
    if len(paths) > 10_000:
        raise LifecycleError("evidence-subject-mismatch", "source inventory exceeds file limit")
    inventory = []
    total_bytes = 0
    for path in paths:
        normalized = normalize_repo_path(path, label="evidence source")
        entry_mode, entry_digest, size = _evidence_source_entry(root, normalized, product)
        total_bytes += size
        if total_bytes > 512 * 1024 * 1024:
            raise LifecycleError("evidence-subject-mismatch", "source inventory exceeds byte limit")
        inventory.append({"path": normalized, "mode": entry_mode, "sha256": entry_digest})
    content = canonical_digest(inventory)
    build_path = descriptor["buildArtifactPath"]
    return {
        "id": descriptor["id"],
        "commitOid": product.source.head if product is not None else _current_git_commit(root),
        "contentDigest": content,
        "buildDigest": _evidence_file_digest(root, build_path, product, "evidence build")
        if build_path is not None
        else content,
        "configurationDigest": _path_inventory_digest(root, descriptor["configurationPaths"], product=product),
        "oracleDigest": _path_inventory_digest(root, descriptor["oraclePaths"], product=product),
    }


def _evidence_source_entry(root: Path, path: str, product: _BoundEvidenceProduct | None) -> tuple[str, str, int]:
    if product is not None:
        entry = product.read(path, contained_symlinks=True)
        if entry["kind"] == "missing":
            raise LifecycleError("evidence-subject-mismatch", "source inventory file is unavailable")
        return entry["mode"], entry["sha256"], entry["bytes"]
    candidate = root / path
    try:
        mode = candidate.lstat().st_mode
    except OSError:
        raise LifecycleError("evidence-subject-mismatch", "source inventory file is unavailable") from None
    if stat.S_ISLNK(mode):
        try:
            target = str(candidate.readlink())
            resolved = candidate.resolve(strict=True)
        except OSError:
            raise LifecycleError("evidence-subject-mismatch", "source symlink is unavailable") from None
        if not resolved.is_relative_to(root.resolve()):
            raise LifecycleError("evidence-subject-mismatch", "source symlink escapes repository")
        data = os.fsencode(target)
        return "120000", sha256_hex(data), len(data)
    if not stat.S_ISREG(mode):
        raise LifecycleError("evidence-subject-mismatch", "unsupported source inventory file")
    data = read_stable_repository_file(root, path, max_bytes=64 * 1024 * 1024, label="evidence source")
    return "100755" if mode & stat.S_IXUSR else "100644", sha256_hex(data), len(data)


def _current_git_commit(root: Path) -> str:
    try:
        process = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=root, capture_output=True, check=False, timeout=20
        )
        value = process.stdout.decode("ascii").strip()
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        raise LifecycleError("evidence-subject-mismatch", "component commit is unavailable") from None
    if process.returncode or len(value) not in {40, 64}:
        raise LifecycleError("evidence-subject-mismatch", "component commit is unavailable")
    return value


def _evidence_file_digest(root: Path, path: str, product: _BoundEvidenceProduct | None, label: str) -> str:
    if product is not None:
        entry = product.read(path)
        if entry["kind"] != "file":
            raise LifecycleError("evidence-subject-mismatch", f"{label} is not a regular file")
        return entry["sha256"]
    return sha256_hex(read_stable_repository_file(root, path, max_bytes=64 * 1024 * 1024, label=label))


def _path_inventory_digest(root: Path, paths: list[str], *, product: _BoundEvidenceProduct | None = None) -> str:
    return canonical_digest(
        [
            {
                "path": path,
                "sha256": _evidence_file_digest(root, path, product, "evidence configuration or oracle"),
            }
            for path in paths
        ]
    )


def _validate_evidence_references(
    root: Path,
    receipt: dict[str, Any],
    *,
    descriptor: dict[str, Any] | None = None,
    _depth: int = 0,
    _origin: dict[str, Any] | None = None,
) -> None:
    # Bound inherited chains as well as each individual referenced artifact.
    if _depth > 32:
        raise LifecycleError("evidence-artifact-invalid", "inherited evidence chain is too deep")
    payload = receipt["payload"]
    kind = payload["schemaVersion"]
    if not _depth and kind == "agent-composite-applicability.v1":
        # Only the independently frozen expected descriptor supplies the origin.
        # Neither a predecessor's payload nor its claimed PASS chooses requirements.
        if descriptor is None or "originValidation" not in descriptor:
            raise LifecycleError("evidence-provenance-unsupported", "predecessor expectations are unbound")
        _origin = descriptor["originValidation"]
    if _depth:
        if receipt["producer"]["guarantee"] != "DECLARED":
            raise LifecycleError("evidence-provenance-unsupported", "unsupported inherited producer guarantee")
        if kind != "agent-composite-applicability.v1":
            if _origin is None:
                raise LifecycleError("evidence-provenance-unsupported", "predecessor expectations are unbound")
            # Each intervening subject is hash-bound and compared below against its
            # parent. Thus this historic subject differs from the current independently
            # computed subject only by commitOid before it reaches this leaf.
            candidate = classify_evidence_candidate(
                receipt, descriptor=_origin, evidence_id=receipt["evidenceId"], expected_subject=receipt["subject"]
            )
            if candidate["status"] != "DATA_CANDIDATE":
                raise LifecycleError("evidence-provenance-unsupported", "unsupported inherited evidence")
    refs: list[dict[str, Any]] = []
    if kind == "agent-command-observation.v1":
        for command in payload["commands"]:
            refs.extend((command["stdout"], command["stderr"]))
            refs.extend(case["evidence"] for case in command["cases"] if case["evidence"] is not None)
    elif kind == "agent-composite-applicability.v1":
        refs.append(payload["previousReceipt"])
    else:
        refs.append(payload["observationArtifact"])
    previous_raw = None
    for ref in refs:
        raw = read_stable_repository_file(root, ref["path"], max_bytes=8_388_608, label="evidence referenced artifact")
        if len(raw) != ref["bytes"] or sha256_hex(raw) != ref["sha256"]:
            raise LifecycleError("evidence-artifact-invalid", "referenced evidence bytes differ")
        if kind == "agent-composite-applicability.v1":
            previous_raw = raw
    if kind != "agent-composite-applicability.v1":
        return
    previous = load_evidence_receipt_bytes(_validated_cast(bytes, previous_raw))
    if previous["evidenceId"] != receipt["evidenceId"]:
        raise LifecycleError("evidence-subject-mismatch", "inherited evidence id differs")
    if payload["currentSubjectDigest"] != canonical_digest(receipt["subject"]):
        raise LifecycleError("evidence-subject-mismatch", "current subject digest differs")
    if payload["componentIds"] != [item["id"] for item in receipt["subject"]["components"]]:
        raise LifecycleError("evidence-subject-mismatch", "inherited component ids differ")
    if payload["previousSubjectDigest"] != canonical_digest(previous["subject"]):
        raise LifecycleError("evidence-subject-mismatch", "previous subject digest differs")
    current = receipt["subject"]
    prior = previous["subject"]
    current_lineage = {key: value for key, value in current.items() if key != "components"}
    prior_lineage = {key: value for key, value in prior.items() if key != "components"}
    current_components = [
        {key: value for key, value in item.items() if key != "commitOid"} for item in current["components"]
    ]
    prior_components = [
        {key: value for key, value in item.items() if key != "commitOid"} for item in prior["components"]
    ]
    if current_lineage != prior_lineage or current_components != prior_components:
        raise LifecycleError("evidence-subject-mismatch", "composite changed more than history")
    _validate_evidence_references(root, previous, _depth=_depth + 1, _origin=_origin)


def _validate_release_full_validation(
    state: dict[str, Any],
    root: Path,
    *,
    release_full_receipt_path: str | None,
    state_path: Path,
    outputs: set[str],
) -> dict[str, Any] | None:
    manifest_path = state.get("manifestPath")
    if not isinstance(manifest_path, str) or not manifest_path:
        if release_full_receipt_path is None:
            return None
        raise LifecycleError(
            "release-full-validation-not-enabled",
            "release-full validation is not enabled for this legacy workflow state",
        )
    manifest_rel = normalize_repo_path(manifest_path, label="plan manifest")
    manifest = read_json_object(root / manifest_rel, label="plan manifest")
    manifest_validation = manifest.get("validation")
    if not (
        isinstance(manifest_validation, dict)
        and ("checkCatalog" in manifest_validation or "validationLadderProfile" in manifest_validation)
    ):
        if release_full_receipt_path is None:
            return None
        raise LifecycleError(
            "release-full-validation-not-enabled", "release-full validation is not enabled by the frozen manifest"
        )
    if release_full_receipt_path is None:
        raise LifecycleError(
            "release-full-validation-required", "the frozen validation ladder requires a fresh release-full receipt"
        )
    if not isinstance(manifest_validation, dict):
        raise LifecycleError("release-full-validation-invalid", "manifest validation authority is invalid")
    catalog = manifest_validation.get("checkCatalog")
    profile_reference = manifest_validation.get("validationLadderProfile")
    if not isinstance(catalog, dict) or not isinstance(profile_reference, dict):
        raise LifecycleError("release-full-validation-invalid", "validation ladder authority is incomplete")
    checks = catalog.get("checks")
    if not isinstance(checks, list) or not checks:
        raise LifecycleError("release-full-validation-invalid", "validation check catalog is empty")
    required_check_ids = sorted(
        item["id"] for item in checks if isinstance(item, dict) and isinstance(item.get("id"), str)
    )
    if len(required_check_ids) != len(checks):
        raise LifecycleError("release-full-validation-invalid", "validation check catalog is malformed")
    manifest_digest = canonical_digest(manifest)
    if state.get("planDigest") != manifest_digest:
        raise LifecycleError("release-full-validation-stale", "workflow plan lineage is stale")
    lock_rel = str(Path(manifest_rel).parent / "plan.lock.json")
    lock = read_json_object(root / lock_rel, label="plan lock")
    if lock.get("manifestHash") != manifest_digest:
        raise LifecycleError("release-full-validation-stale", "plan lock lineage is stale")
    receipt_rel = normalize_repo_path(release_full_receipt_path, label="release-full validation receipt")
    receipt = read_json_object(root / receipt_rel, label="release-full validation receipt")
    identity = artifact_identity(root, receipt_rel, receipt)
    if state.get("schemaVersion") == WORKFLOW_STATE_V7:
        require_release_receipt_destination(root, state, receipt_rel, outputs)
    current = _capture_release_current_tree(
        root,
        source_revision=str(state.get("sourceRevision")),
        state=state,
        state_path=state_path,
        release_receipt=identity,
    )
    validation = require_release_full_validation_receipt(
        receipt,
        source_revision=str(state.get("sourceRevision")),
        current_tree_digest=current["currentTreeDigest"],
        plan_digest=manifest_digest,
        plan_lock_digest=canonical_digest(lock),
        catalog_digest=str(catalog.get("catalogDigest")),
        required_check_ids=required_check_ids,
    )
    require_artifact_identity(root, identity, label="release-full validation receipt")
    return {"receipt": identity, "validation": validation, "currentTree": current}


def release_current_tree_digest(state_path: Path) -> str:
    """Return the current release-tree digest for a FINAL_AUDIT workflow."""
    from agent_lifecycle.workflow.artifacts import package_root
    from agent_lifecycle.workflow.state import load_state

    state = load_state(state_path)
    if state.get("schemaVersion") != WORKFLOW_STATE_V7:
        raise LifecycleError(
            "release-tree-version-required",
            "release tree digest requires current workflow state schema",
        )
    if state.get("phase") != "FINAL_AUDIT":
        raise LifecycleError("invalid-phase", "release tree digest requires FINAL_AUDIT phase")
    current = _capture_release_current_tree(
        package_root(state_path, state),
        source_revision=state["sourceRevision"],
        state=state,
        state_path=state_path,
    )
    return str(current["currentTreeDigest"])


def _capture_release_current_tree(
    root: Path,
    *,
    source_revision: str,
    state: dict[str, Any],
    state_path: Path,
    release_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    write_paths = sorted(
        {
            path
            for task in state.get("tasks", [])
            if isinstance(task, dict)
            for path in task.get("writes", [])
            if isinstance(path, str)
        }
    )
    products = []
    baselines: set[str] = set()
    for task in state.get("tasks", []):
        if not isinstance(task, dict) or task.get("status") != "ACCEPTED":
            continue
        product = capture_attempt_product(root, state, task)
        if product is None:
            continue
        baselines.add(product["baselineSha"])
        result = require_artifact_identity(root, task["result"], label="accepted task result")
        require_current_task_change_set(result, product)
        products.extend(product["entries"])
    if state.get("schemaVersion") == WORKFLOW_STATE_V7:
        current = capture_release_change_set(
            root,
            baseline=source_revision,
            write_paths=write_paths,
            verified_ignored=partial(verified_release_paths, root, state_path, state, release_receipt),
        )
    else:
        inventory = capture_task_change_set(root, baseline=source_revision, write_paths=write_paths)
        changed_paths = inventory["allChangedFiles"]
        current = capture_task_change_set(root, baseline=source_revision, write_paths=changed_paths)
        if current["allChangedFiles"] != changed_paths or current["changedFiles"] != changed_paths:
            raise LifecycleError("release-full-validation-tree-race", "Release tree changed during capture")
    if baselines - {current["baselineSha"]}:
        raise LifecycleError("release-product-mismatch", "Accepted task and release baselines differ")
    if products:
        observed = {entry["path"]: entry for entry in current["entries"]}
        for entry in products:
            if observed.get(entry["path"]) != entry:
                raise LifecycleError(
                    "release-product-mismatch", "Release differs from an accepted task product", {"path": entry["path"]}
                )
    body = {
        "schemaVersion": "agent-release-current-tree.v1",
        "baselineSha": current["baselineSha"],
        "changedFiles": current["changedFiles"],
        "fileSetHash": current["fileSetHash"],
        "diffHash": current["diffHash"],
        "snapshotHash": current["snapshotHash"],
    }
    return {**current, "currentTreeDigest": canonical_digest(body)}
