"""Identify frozen controller files in a managed task's Git observations."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_lifecycle.changesets.git import changed_path_inventory
from agent_lifecycle.changesets.snapshot import (
    require_changed_file_limit,
    require_product_separation,
    require_visible_writes,
    task_changed_paths,
)
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, load_json_object
from agent_lifecycle.contracts.operator_signature import FREEZE_SIGNATURE_NAME
from agent_lifecycle.contracts.ownership_paths import (
    is_under_authority_path,
    normalize_authority_path,
    observed_authority_paths,
    ownership_comparisons,
    require_manifest_authority_paths,
)
from agent_lifecycle.contracts.paths import normalize_repo_path, read_stable_repository_file
from agent_lifecycle.contracts.workflow_state_authority import historical_snapshots
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7
from agent_lifecycle.contracts.workflow_storage import verified_storage_paths
from agent_lifecycle.freeze import verify_plan_package_integrity
from agent_lifecycle.workflow.artifacts import artifact_path
from agent_lifecycle.workflow.authority_ownership import (
    signed_grant_paths,
    verified_authority_paths,
    verified_initial_state,
)
from agent_lifecycle.workflow.runtime_ownership import (
    observed_audit,
    require_snapshot_packets,
    verified_attempt_paths,
    verified_audit_path,
    verified_plan_runtime_paths,
    verified_prior_audit,
    verified_runtime_paths,
)
from agent_lifecycle.workflow.task_snapshots import task_result_freshness_required


def _read(root: Path, path: str) -> bytes:
    return read_stable_repository_file(root, path, max_bytes=MAX_JSON_INPUT_BYTES, label="adopted plan")


def _verified_inventory(
    root: Path,
    state: dict[str, Any],
    packet: dict[str, Any],
    *,
    observe_manifest: Callable[[bytes], None] | None = None,
    signed: set[str] | None = None,
) -> tuple[dict[str, Any], set[str]]:
    path = state["manifestPath"]
    manifest_bytes = _read(root, path)
    manifest = load_json_object(manifest_bytes, label="adopted manifest")
    digest = canonical_digest(manifest)
    if digest != state.get("planDigest") or digest != packet.get("manifestDigest"):
        raise LifecycleError("plan-manifest-identity-mismatch", "Adopted plan manifest differs")
    package = manifest.get("package")
    directory = package.get("planArtifactRoot") if isinstance(package, dict) else None
    if not isinstance(directory, str) or not directory.rstrip("/"):
        raise LifecycleError("plan-manifest-identity-mismatch", "Adopted plan has no artifact directory")
    directory = directory.rstrip("/")
    lock_path = f"{directory}/plan.lock.json"
    raw = _read(root, lock_path)
    if hashlib.sha256(raw).hexdigest() != packet["planLockSha256"]:
        raise LifecycleError("plan-lock-identity-mismatch", "Adopted plan lock differs")
    lock = load_json_object(raw, label="adopted lock")
    verification = verify_plan_package_integrity(manifest, lock, repository_root=root)
    if observe_manifest is not None:
        observe_manifest(manifest_bytes)
    if verification.get("filesystemVerified") is not True:
        return manifest, set()
    files = {entry["path"] for entry in verification["entries"] if entry["path"].startswith(directory + "/")}
    if path not in files:
        return manifest, set()
    signature = verification.get("operatorSignature")
    if signed is not None and isinstance(signature, dict) and _bound_signature(state, manifest, signature):
        signed.add(signature["artifact"]["path"])
    return manifest, files | {lock_path}


def _bound_signature(state: dict, manifest: dict, signature: dict) -> bool:
    return (
        state.get("schemaVersion") == WORKFLOW_STATE_V7
        and signature.get("mode") == "required"
        and signature.get("signatureVerified") is True
        and manifest.get("status") == "FROZEN"
        and manifest["package"].get("id") == state["packageId"]
        and manifest.get("planRevision") == state["planRevision"]
        and manifest.get("baseRevision", {}).get("sha") == state["sourceRevision"]
        and manifest.get("operatorSignaturePolicy") == state.get("operatorSignaturePolicy")
    )


def _plan_was_adopted(state: dict[str, Any]) -> bool:
    return any(op.get("eventType") == "plan-adopted" for op in state["operationLedger"].values())


def _require_product_inventory(state: dict[str, Any], files: set[str]) -> None:
    if state.get("manifestPath") not in files and _plan_was_adopted(state):
        raise LifecycleError("plan-manifest-identity-mismatch", "Adopted manifest is outside the verified inventory")


def _protected_product_paths(
    state: dict[str, Any], manifest: dict[str, Any], frozen: set[str], *, prospective: dict[str, Any] | None = None
) -> set[str]:
    """Identify controller destinations before reading any product bytes."""
    storage = state["storage"]["root"]
    paths = {storage.removesuffix(".storage"), storage, state["eventLog"], state["manifestPath"]}
    paths.update(frozen)
    paths.update(signed_grant_paths(state))
    package = manifest["package"]
    plan_root = package["planArtifactRoot"].rstrip("/")
    paths.add(plan_root + "/plan.lock.json")
    if state.get("schemaVersion") == WORKFLOW_STATE_V7 and manifest.get("operatorSignatureAuthority"):
        paths.add(plan_root + "/" + FREEZE_SIGNATURE_NAME)
    if not isinstance(package.get("artifactRoot"), str) or not package["artifactRoot"].rstrip("/"):
        raise LifecycleError("task-snapshot-artifact-binding", "Invalid task artifact root")
    directory = package["artifactRoot"].rstrip("/") + "/workflow/task-packets"
    paths.add(f"{directory}/index.json")
    for owner in state["tasks"]:
        paths.add(f"{directory}/{owner['id']}.task-packet.json")
        attempt = owner.get("attempt", 0)
        if prospective is not None and owner["id"] == prospective["id"]:
            attempt = prospective["attempt"]
        templates = owner.get("artifactPaths")
        for role in templates if isinstance(templates, dict) else ():
            paths.add(artifact_path(owner, role, attempt))
        for gate in owner.get("controllerGates", []):
            if isinstance(gate.get("receiptPath"), str):
                paths.add(gate["receiptPath"])
    return paths


def _require_start_separation(
    root: Path, state: dict[str, Any], task: dict[str, Any], manifest: dict[str, Any], frozen: set[str]
) -> None:
    _require_product_inventory(state, frozen)
    protected = _protected_product_paths(state, manifest, frozen, prospective=task)
    require_product_separation(root, task.get("writes", []), protected)


def _verified_intake_paths(
    root: Path,
    state_path: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    manifest: dict[str, Any],
    frozen: set[str],
    ignored: set[str],
) -> set[str]:
    from agent_lifecycle.compiler.task_packets import verified_packet_paths
    from agent_lifecycle.contracts.workflow_state_authority import require_storage_root
    from agent_lifecycle.workflow.runtime_ownership import require_snapshot_packets

    require_storage_root(state_path, state)
    _require_start_separation(root, state, task, manifest, frozen)
    initial = verified_initial_state(root, state_path, state, ignored)
    directory = manifest["package"]["planArtifactRoot"].rstrip("/")
    frozen.update(ignored & {state["manifestPath"], f"{directory}/plan.lock.json"})
    if "path" not in state["packetSet"]:
        packets = manifest["package"]["artifactRoot"].rstrip("/") + "/workflow/task-packets/"
        adopted = _plan_was_adopted(state)
        if adopted or any(path.startswith(packets) for path in ignored):
            hashes = require_snapshot_packets(root, state, task, manifest, adopted=adopted)
            initial.update(verified_packet_paths(manifest, hashes, ignored, read=lambda path: _read(root, path)))
    return initial


def verified_snapshot_paths(
    root: Path,
    state_path: Path,
    state: dict[str, Any],
    candidates: set[str],
    *,
    verify_commit: Callable[[dict[str, dict[str, Any]]], str] | None = None,
) -> dict[str, str | None]:
    """Prove ignored controller paths for managed task and release snapshots."""
    from agent_lifecycle.compiler.task_packets import verified_packet_paths
    from agent_lifecycle.contracts.workflow_state_authority import require_storage_root

    require_storage_root(state_path, state)
    journal_hash, manifest_hash = hashlib.sha256(), hashlib.sha256()
    verified = verified_authority_paths(
        root, state_path, state, candidates, observe_line=journal_hash.update, verify_commit=verify_commit
    )
    manifest, files = _verified_inventory(root, state, state["packetSet"], observe_manifest=manifest_hash.update)
    directory = manifest["package"]["planArtifactRoot"].rstrip("/")
    files.update({state["manifestPath"], f"{directory}/plan.lock.json"})
    verified.update(files & candidates)
    hashes = {task["id"]: task["packet"]["sha256"] for task in state["tasks"]}
    verified.update(verified_packet_paths(manifest, hashes, candidates, read=lambda path: _read(root, path)))
    # Pinned canonical files have already been verified against fixed identities.
    proofs: dict[str, str | None] = dict.fromkeys(verified)
    for name, digest in ((state["manifestPath"], manifest_hash), (state["eventLog"], journal_hash)):
        if name in verified:
            proofs[name] = digest.hexdigest()
    return proofs


def classify_controller_files(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    entries: list[dict[str, Any]],
    *,
    state_path: Path | None = None,
    audit_identity: dict[str, Any] | None = None,
    review_identity: dict[str, Any] | None = None,
    before_start: bool = False,
    ignored_at_start: set[str] | frozenset[str] = frozenset(),
    verified_evidence: set[str] | None = None,
) -> None:
    """Use the same adopted inventory in managed audit and application."""
    candidates = {entry["path"] for entry in entries if entry["category"] == "unowned"}
    if not task_result_freshness_required(state) or not isinstance(state.get("manifestPath"), str):
        return
    signed: set[str] = set()
    manifest, frozen = _verified_inventory(root, state, state["packetSet"], signed=signed)
    frozen.update(signed)
    initial: set[str] = set()
    if before_start and state_path is not None and state["schemaVersion"] == WORKFLOW_STATE_V7:
        initial = _verified_intake_paths(root, state_path, state, task, manifest, frozen, candidates & ignored_at_start)
    runtime = verified_runtime_paths(root, state, task, candidates, manifest, review_identity=review_identity)
    runtime.update(initial)
    runtime.update(
        verified_plan_runtime_paths(
            root, state, task, manifest, candidates - frozen - runtime, before_start=before_start
        )
    )
    if audit_identity is not None and audit_identity.get("path") in candidates:
        runtime.update(verified_audit_path(root, task, audit_identity, review_identity, entries))
    if verified_evidence:
        runtime.update(candidates & verified_evidence)
    if state_path is not None:
        runtime.update(
            verified_authority_paths(
                root,
                state_path,
                state,
                candidates - initial,
                # Ownership of the current grant says nothing about a prior grant.
                check_grant=bool(signed) and (bool(state.get("priorSnapshots")) or _unowned_grant(root, state, task)),
            )
        )
        runtime.update(_retained_paths(root, state, task, candidates, manifest))
    remaining = candidates - frozen - runtime
    storage = state.get("storage")
    if isinstance(storage, dict) and any(path.startswith(f"{storage.get('root')}/objects/") for path in remaining):
        runtime.update(remaining & verified_storage_paths(root, state))
        remaining.difference_update(runtime)
    if remaining and state.get("priorSnapshots"):
        runtime.update(verified_prior_paths(root, state, task, remaining))
    _assign_controller_categories(entries, frozen, runtime)


def _assign_controller_categories(entries: list[dict[str, Any]], frozen: set[str], runtime: set[str]) -> None:
    for entry in entries:
        if entry["category"] != "unowned":
            continue
        if entry["path"] in frozen:
            entry.update(category="plan-authority", owners=["controller"])
        elif entry["path"] in runtime:
            entry.update(category="runtime-artifact", owners=["controller"])


def _prior_task(state: dict[str, Any], snapshot: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    revision = snapshot.get("planRevision")
    current = state.get("planRevision")
    if type(revision) is not int or type(current) is not int or not 0 < revision < current:
        return None
    if snapshot.get("planDigest") == state.get("planDigest") or not task_result_freshness_required(snapshot):
        return None
    if any(not state.get(key) or snapshot.get(key) != state[key] for key in ("runId", "packageId")):
        return None
    tasks = snapshot.get("tasks")
    if not isinstance(tasks, list) or not isinstance(snapshot.get("manifestPath"), str):
        return None
    matches = [item for item in tasks if isinstance(item, dict) and item.get("id") == task_id]
    return matches[0] if len(matches) == 1 else None


def verified_prior_paths(root: Path, state: dict[str, Any], task: dict[str, Any], candidates: set[str]) -> set[str]:
    """Reopen only observed historical files with a retained plan and packet binding."""
    verified: set[str] = set()
    for snapshot in historical_snapshots(state, root=root):
        if not isinstance(snapshot, dict):
            continue
        prior = _prior_task(state, snapshot, task["id"])
        if prior is None:
            continue
        if not prior.get("result") and snapshot.get("sourceRevision") != state.get("sourceRevision"):
            continue
        policy = snapshot.get("operatorSignaturePolicy")
        if (
            state.get("schemaVersion") == WORKFLOW_STATE_V7
            and isinstance(policy, dict)
            and policy.get("mode") == "required"
            and policy == state.get("operatorSignaturePolicy")
        ):
            snapshot = dict(snapshot, schemaVersion=WORKFLOW_STATE_V7)
        verified.update(_prior_inventory(root, snapshot, prior, candidates))
    return verified


def _observed_identity(ref: object, candidates: set[str]) -> dict | None:
    return ref if isinstance(ref, dict) and ref.get("path") in candidates else None


def _prior_packet_paths(snapshot: dict) -> set[str]:
    packets = [snapshot["packetSet"], *(owner.get("packet") for owner in snapshot["tasks"] if isinstance(owner, dict))]
    paths = {ref["path"] for ref in packets if isinstance(ref, dict) and isinstance(ref.get("path"), str)}
    return paths if len(paths) == len(snapshot["tasks"]) + 1 else set()


def _prior_plan(root: Path, snapshot: dict, prior: dict, packets: set[str]) -> tuple[dict, set[str]]:
    from agent_lifecycle.compiler.task_packets import verified_packet_paths

    signed: set[str] = set()
    manifest, frozen = _verified_inventory(root, snapshot, snapshot["packetSet"], signed=signed)
    if frozen:
        frozen.update(signed)
    if not frozen or manifest.get("planRevision") != snapshot["planRevision"] or packets & frozen:
        raise LifecycleError("runtime-binding-mismatch", "Archived inventory does not match the prior plan")
    # A single completed task already binds its packet and index through verified_runtime_paths.
    if prior.get("result") is None or len(packets) > 2:
        hashes = require_snapshot_packets(root, snapshot, prior, manifest, adopted=True)
        if verified_packet_paths(manifest, hashes, packets, read=lambda p: _read(root, p)) != packets:
            raise LifecycleError("runtime-binding-mismatch", "Archived packets differ from the frozen plan")
    return manifest, frozen


def _prior_inventory(root: Path, snapshot: dict, prior: dict, candidates: set[str]) -> set[str]:
    packets = _prior_packet_paths(snapshot)
    result = prior.get("result")
    blocker = prior.get("blocker")
    report = blocker.get("implementationAuditReport") if isinstance(blocker, dict) else None
    review = _observed_identity(prior.get("unappliedRework"), candidates)
    directory = snapshot["manifestPath"].rpartition("/")[0] + "/"
    if not packets or not (
        report
        or review
        or prior.get("attemptHistory")
        or packets & candidates
        or _observed_identity(result, candidates)
        or any(p.startswith(directory) for p in candidates)
    ):
        return set()
    manifest, frozen = _prior_plan(root, snapshot, prior, packets)
    if result is None:
        if prior.get("attempt") != 0 or prior.get("status") not in {"READY", "PENDING"}:
            return set()
        return candidates & (frozen | packets)
    if not isinstance(result, dict) or not isinstance(result.get("path"), str):
        return set()
    paths = {snapshot["packetSet"]["path"], prior["packet"]["path"], result["path"]}
    siblings = packets - paths
    audit = observed_audit(report, manifest, prior, candidates)
    required = paths | candidates
    if audit and prior.get("unappliedRework"):
        review = prior["unappliedRework"]
        required.add(prior["unappliedRework"]["path"])
    runtime = verified_runtime_paths(root, snapshot, prior, required, manifest, review_identity=review)
    if not paths <= runtime or runtime & (frozen | siblings) or result["path"] in packets:
        raise LifecycleError("runtime-binding-mismatch", "Ambiguous archived controller inventory")
    verified = runtime | frozen | siblings
    _include_prior_reports(root, snapshot, prior, manifest, audit, verified)
    return candidates & verified


def _include_prior_reports(
    root: Path, snapshot: dict, prior: dict, manifest: dict, audit: dict | None, verified: set[str]
) -> None:
    if prior.get("attemptHistory"):
        # Historical snapshots omit budgets. Use the verified plan that governed these attempts.
        archived = dict(snapshot, budgets=manifest.get("orchestration"))
        earlier = verified_attempt_paths(root, archived, prior, manifest)
        if earlier & verified:
            raise LifecycleError("runtime-binding-mismatch", "Overlapping archived attempts")
        verified.update(earlier)
    if audit:
        retained = verified_prior_audit(root, snapshot, prior, audit, manifest)
        if retained & verified:
            raise LifecycleError("runtime-binding-mismatch", "Overlapping archived report")
        verified.update(retained)


def _path_ownership(raw_path: str, scopes: dict[str, list[str]], repository_root: Path | None) -> dict[str, Any]:
    """Match in policy order so restrictions always take precedence over grants."""
    path = normalize_repo_path(raw_path, label="changed file path")
    with ownership_comparisons(repository_root) as compare:
        matches = {category: [root for root in roots if compare(path, root)] for category, roots in scopes.items()}
    for category, matched in matches.items():
        if not matched:
            continue
        if (
            category not in {"forbidden", "read-only"}
            and repository_root is not None
            and any(not is_under_authority_path(path, prefix) for prefix in matched)
        ):
            raise LifecycleError("ambiguous-authority-path", "filesystem alias would broaden a write grant")
        return {"path": path, "category": category, "matched": matched}
    return {"path": path, "category": "unowned"}


def _write_grants(
    state: dict[str, Any], task: dict[str, Any], repository_root: Path | None, include_plan_scope: bool
) -> tuple[dict[str, Any], list[str], list[str]]:
    policy_value = state.get("writePolicy")
    policy = policy_value if isinstance(policy_value, dict) else {}
    tasks_value = state.get("tasks")
    planned_tasks = tasks_value if isinstance(tasks_value, list) else []
    require_manifest_authority_paths(
        {
            **policy,
            "workstreams": [
                item for item in planned_tasks if isinstance(item, dict) and item.get("id") != task.get("id")
            ]
            + [task],
        },
        operation_root=repository_root,
    )
    writes = [
        normalize_authority_path(path, label="task write path")
        for path in task.get("writes", [])
        if isinstance(path, str)
    ]
    plan_writes = []
    if include_plan_scope:
        plan_writes = [
            normalize_authority_path(path, label="plan write path")
            for planned_task in state.get("tasks", [])
            if isinstance(planned_task, dict) and planned_task.get("id") != task.get("id")
            for path in planned_task.get("writes", [])
            if isinstance(path, str)
        ]
    return policy, writes, plan_writes


def _ordered_scopes(
    policy: dict[str, Any], task: dict[str, Any], writes: list[str], plan_writes: list[str]
) -> dict[str, list[str]]:
    forbidden_roots = [
        normalize_authority_path(path, label="forbidden write path")
        for path in [*policy.get("forbiddenWrites", []), *task.get("forbiddenWrites", [])]
        if isinstance(path, str)
    ]
    read_only_roots = [
        normalize_authority_path(path, label="read-only path")
        for path in [*policy.get("readOnly", []), *task.get("readOnly", [])]
        if isinstance(path, str)
    ]
    lead_owned_roots = [
        normalize_authority_path(item["path"], label="lead-owned path")
        for item in [*policy.get("leadOwned", []), *task.get("leadOwned", [])]
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    ]
    return {
        "forbidden": forbidden_roots,
        "read-only": read_only_roots,
        "task-owned": writes,
        "plan-owned": plan_writes,
        "lead-owned": lead_owned_roots,
    }


def _unowned_grant(root: Path, state: dict, task: dict) -> bool:
    # An absent file has no Git entry. Verify the recorded destinations independently.
    grant = signed_grant_paths(state)
    if not grant:
        return False
    policy, writes, planned = _write_grants(state, task, root, True)
    scopes = _ordered_scopes(policy, task, writes, planned)
    return any(_path_ownership(name, scopes, root)["category"] == "unowned" for name in grant)


def _check_submission_grant(
    root: Path | None, state_path: Path | None, state: dict, task: dict, before_start: bool
) -> None:
    if not before_start and root is not None and state_path is not None and _unowned_grant(root, state, task):
        verified_authority_paths(root, state_path, state, set(), check_grant=True)


def validate_task_write_scope(
    state: dict[str, Any],
    task: dict[str, Any],
    result: dict[str, Any],
    *,
    changed_files: list[str] | None = None,
    include_plan_scope: bool = False,
    repository_root: Path | None = None,
    protected_only: bool = False,
    state_path: Path | None = None,
    audit_identity: dict[str, Any] | None = None,
    review_identity: dict[str, Any] | None = None,
    verified_evidence: set[str] | None = None,
    before_start: bool = False,
    ignored_at_start: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    changed_files = result.get("changedFiles") if changed_files is None else changed_files
    if not isinstance(changed_files, list) or not all(isinstance(path, str) for path in changed_files):
        raise LifecycleError("task-result-invalid", "task result changedFiles must be a list of strings")
    changed_files = observed_authority_paths(changed_files, operation_root=repository_root)
    policy, writes, plan_writes = _write_grants(state, task, repository_root, include_plan_scope)
    if not writes:
        if changed_files and (state.get("manifestPath") or state.get("packetSet")):
            raise LifecycleError(
                "task-write-scope-missing",
                "adopted task state has changed files but no write scope",
                {"taskId": task.get("id"), "changedFiles": changed_files},
            )
        return {
            "schemaVersion": "agent-task-ownership-receipt.v1",
            "status": "SKIPPED_NO_WRITE_SCOPE",
            "runId": state.get("runId"),
            "packageId": state.get("packageId"),
            "taskId": task.get("id"),
            "attempt": task.get("attempt"),
            "planDigest": state.get("planDigest"),
            "sourceRevision": state.get("sourceRevision"),
            "changedFileCount": len(changed_files),
            "entries": [],
            "blockers": [],
        }
    scopes = _ordered_scopes(policy, task, writes, plan_writes)
    entries = [_path_ownership(path, scopes, repository_root) for path in changed_files]
    if (
        include_plan_scope
        and not protected_only
        and repository_root is not None
        and "sourceWorktreeBinding" not in task
    ):
        classify_controller_files(
            repository_root,
            state,
            task,
            entries,
            state_path=state_path,
            audit_identity=audit_identity,
            review_identity=review_identity,
            verified_evidence=verified_evidence,
            before_start=before_start,
            ignored_at_start=ignored_at_start,
        )
    if protected_only:
        _check_submission_grant(repository_root, state_path, state, task, before_start)
    blocking_categories = {"forbidden", "read-only"} if protected_only else {"forbidden", "read-only", "unowned"}
    blockers = [entry for entry in entries if entry["category"] in blocking_categories]
    receipt = {
        "schemaVersion": "agent-task-ownership-receipt.v1",
        "status": "PASS" if not blockers else "FAIL",
        "runId": state.get("runId"),
        "packageId": state.get("packageId"),
        "taskId": task.get("id"),
        "attempt": task.get("attempt"),
        "planDigest": state.get("planDigest"),
        "sourceRevision": state.get("sourceRevision"),
        "changedFileCount": len(entries),
        "entries": entries,
        "blockers": blockers,
    }
    if blockers:
        message = "task result changed files are outside task write scope"
        if before_start:
            message = "changes outside permitted scope already exist before task start"
        raise LifecycleError("task-ownership-violation", message, {"ownership": receipt})
    return receipt


def check_protected_intake(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
    *,
    state_path: Path | None = None,
) -> None:
    """Refuse existing protected changes before charging a managed attempt."""
    policy = state.get("writePolicy")
    if not task_result_freshness_required(state):
        return
    same_root_v7 = state_path is not None and state["schemaVersion"] == WORKFLOW_STATE_V7
    managed = same_root_v7 or "path" in state["packetSet"]
    if state_path is not None and managed and not _uses_git_inventory(root, task):
        state_path = None
    if state_path is not None and state["schemaVersion"] != WORKFLOW_STATE_V7:
        require_visible_writes(root, task.get("writes", []))
    full_intake = state_path is not None and managed and isinstance(state.get("manifestPath"), str)
    protected = isinstance(policy, dict) and any(
        scope.get(key) for scope in (policy, task) for key in ("forbiddenWrites", "readOnly")
    )
    prospective = dict(task, attempt=attempt)
    for key in ("result", "review", "sourceWorktreeBinding"):
        prospective.pop(key, None)
    if not full_intake:
        if same_root_v7 and state.get("manifestPath"):
            _require_start_separation(root, state, prospective, *_verified_inventory(root, state, state["packetSet"]))
        if not protected:
            return
    paths = task_changed_paths(root, baseline=state["sourceRevision"])
    ignored: set[str] = set()
    if same_root_v7:
        paths, ignored = _product_intake_paths(root, state["sourceRevision"], paths)
    validate_task_write_scope(
        state,
        prospective,
        {},
        changed_files=paths,
        include_plan_scope=True,
        repository_root=root,
        protected_only=not full_intake,
        state_path=state_path,
        before_start=True,
        ignored_at_start=ignored,
    )


def _uses_git_inventory(root: Path, task: dict[str, Any]) -> bool:
    """A standalone plan can carry a source hash without a Git worktree."""
    if "gitMetaPins" in task:
        return True
    for directory in (root, *root.parents):
        try:
            (directory / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LifecycleError("task-write-visibility-unavailable", "Cannot determine Git context") from exc
        return True
    return False


def _retained_paths(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    candidates: set[str],
    manifest: dict[str, Any],
) -> set[str]:
    owners = [task]
    if "path" in state["packetSet"]:
        owners.extend(
            owner
            for owner in state["tasks"]
            if owner["id"] != task["id"]
            and owner.get("status") == "ACCEPTED"
            and owner.get("planCompatibilityReceipt") is None
        )
    verified: set[str] = set()
    for owner in owners:
        if owner.get("attemptHistory"):
            verified.update(candidates & verified_attempt_paths(root, state, owner, manifest))
    return verified


def _product_intake_paths(root: Path, baseline: str, ordinary: list[str]) -> tuple[list[str], set[str]]:
    """Match the product snapshot inventory, keeping tracked paths visible."""
    inventory = changed_path_inventory(root, base=baseline)
    complete = set(inventory.tracked).union(inventory.untracked, ordinary)
    require_changed_file_limit(len(complete))
    ignored = set(inventory.untracked).difference(ordinary, inventory.tracked)
    return sorted(complete), ignored
