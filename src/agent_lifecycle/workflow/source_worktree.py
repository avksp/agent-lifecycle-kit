"""Bind an active attempt to its frozen plan and selected Git checkout."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

from agent_lifecycle.changesets.git_meta import LinkedGitSource, capture_git_meta_pins, hold_linked_git_source
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.authority_io import AuthorityAppendInput
from agent_lifecycle.contracts.ownership_paths import require_manifest_authority_paths
from agent_lifecycle.contracts.paths import normalize_repo_path
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7
from agent_lifecycle.workflow._review_journal import hold_review_journal
from agent_lifecycle.workflow.artifacts import artifact_path, require_artifact_identity
from agent_lifecycle.workflow.events import current_task_starts
from agent_lifecycle.workflow.gates import require_committed_gate_receipts
from agent_lifecycle.workflow.plan_ownership import (
    _verified_inventory,
    check_protected_intake,
    validate_task_write_scope,
    verified_snapshot_paths,
)
from agent_lifecycle.workflow.task_snapshots import capture_linked_task_product, task_result_freshness_required

_DIGEST = "sourceWorktreeBindingDigest"
_MISMATCH = "git-source-binding-mismatch"
_WRITE_POLICY_FIELDS = ("readOnly", "forbiddenWrites", "leadOwned")


def _verified_source_plan(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    if (
        state.get("schemaVersion") != WORKFLOW_STATE_V7
        or not state.get("manifestPath")
        or not task_result_freshness_required(state)
    ):
        raise LifecycleError("git-source-binding-unavailable", "A linked source requires an adopted managed workflow")
    manifest, _ = _verified_inventory(root, state, state["packetSet"])
    _require_frozen_write_policy(state, manifest)
    return manifest


def bind_start_source_worktree(
    state: dict[str, Any],
    task: dict[str, Any],
    manifest: dict[str, Any] | None,
    controller_root: Path,
    source_worktree: Path | None,
    operation_id: str,
    expected_revision: int,
) -> dict[str, str]:
    if source_worktree is None:
        task.pop("sourceWorktreeBinding", None)
        return {}
    if manifest is None or manifest != _verified_source_plan(controller_root, state):
        raise LifecycleError("git-source-binding-unavailable", "A linked source requires an adopted managed workflow")
    frozen = [item for item in manifest["workstreams"] if item.get("id") == task["id"]]
    if len(frozen) != 1 or task.get("writes", []) != frozen[0].get("writes", []):
        raise LifecycleError("git-source-binding-unavailable", "Source write paths differ from the frozen task")
    baseline = state["sourceRevision"]
    if (
        _object(manifest.get("baseRevision")).get("sha") != baseline
        or _object(manifest.get("package")).get("id") != state["packageId"]
        or manifest["planRevision"] != state["planRevision"]
    ):
        raise LifecycleError("git-source-binding-unavailable", "Linked source lineage differs from the frozen plan")
    with hold_linked_git_source(controller_root, controller_root / source_worktree, baseline) as source:
        if source.head != baseline:
            raise LifecycleError("git-source-baseline-mismatch", "Linked source HEAD differs from the frozen baseline")
        require_manifest_authority_paths(
            manifest,
            operation_root=source.root,
            expected_root_identity=source.root_identity,
        )
        check_protected_intake(source.root, state, task, task["attempt"])
        binding = {
            "schemaVersion": "agent-task-source-worktree-binding.v1",
            "runId": state["runId"],
            "packageId": state["packageId"],
            "planDigest": state["planDigest"],
            "planRevision": state["planRevision"],
            "taskId": task["id"],
            "attempt": task["attempt"],
            "operationId": operation_id,
            "stateRevision": expected_revision + 1,
            "baseline": source.baseline,
            **_source_identity(source),
            "writesDigest": canonical_digest(frozen[0].get("writes", [])),
            "gitMetaPins": capture_git_meta_pins(source.root),
        }
    task["sourceWorktreeBinding"] = binding
    return {"sourceWorktreeBindingDigest": canonical_digest(binding)}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _execution_context(
    root: Path, state: dict[str, Any], task: dict[str, Any], events: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    if task.get("status") != "ACCEPTED" or task.get("planCompatibilityReceipt") is None:
        return state, task, events
    from agent_lifecycle.workflow.immutable_input import original_task_from_history

    origin, owner, cutoff = original_task_from_history(state, task, list(events.values()), root=root)
    if cutoff is None or "sourceWorktreeBinding" in task:
        raise LifecycleError(_MISMATCH, "Adopted task must resolve its source from the original attempt")
    return origin, owner, {key: event for key, event in events.items() if event["stateRevision"] < cutoff}


@contextmanager
def hold_attempt_source_worktree(
    root: Path, state: dict[str, Any], task: dict[str, Any]
) -> Iterator[LinkedGitSource | None]:
    eligible = task.get("status") in {"RUNNING", "VERIFYING", "ACCEPTED"}
    if "sourceWorktreeBinding" not in task and not (
        eligible
        and state.get("schemaVersion") == WORKFLOW_STATE_V7
        and task_result_freshness_required(state)
        and any(op.get("eventType") == "task-started" for op in state["operationLedger"].values())
    ):
        yield None
        return
    journal = root / normalize_repo_path(state["eventLog"], label="eventLog")
    with hold_review_journal(root, journal, state) as (events, _):
        current_task = task
        origin, task, events = _execution_context(root, state, task, events)
        binding = task.get("sourceWorktreeBinding")
        start = current_task_starts(events).get(task["id"])
        if "sourceWorktreeBinding" not in task and (start is None or _DIGEST not in start["payload"]):
            yield None
            return
        if not eligible or start is None or not isinstance(binding, dict):
            raise LifecycleError(_MISMATCH, "Linked source requires a matching task start")
        manifest = _verified_source_plan(root, state)
        if origin is not state:
            if not origin.get("manifestPath") or not task_result_freshness_required(origin):
                raise LifecycleError(_MISMATCH, "Original linked task lacks its frozen plan")
            manifest, _ = _verified_inventory(root, origin, origin["packetSet"])
            _require_task_policies(origin, manifest)
        _require_source_start_binding(origin, task, binding, start)
        phases = _committed_phases(root, task, events, start)
        require_committed_gate_receipts(root, origin, task, manifest, phases, current_task)
        if _object(manifest.get("baseRevision")).get("sha") != binding["baseline"]:
            raise LifecycleError(_MISMATCH, "Linked source baseline differs from the frozen manifest")
        with hold_linked_git_source(root, Path(binding["sourceRoot"]), binding["baseline"]) as source:
            _require_current_source(source, binding)
            yield source
            _require_source_pins(source, binding)


def _committed_phases(
    root: Path, task: dict[str, Any], events: dict[str, dict[str, Any]], start: dict[str, Any]
) -> list[tuple[str, str]]:
    """Bind the current attempt to the journal in transition order."""
    phases = [("pre-launch", start["operationId"])]
    roles = {"task-result-committed": ("result", "post-attempt"), "task-accepted": ("review", "pre-acceptance")}
    for event in events.values():
        payload = event["payload"]
        if (
            event["eventType"] not in roles
            or event["stateRevision"] <= start["stateRevision"]
            or payload.get("taskId") != task["id"]
        ):
            continue
        role, phase = roles[event["eventType"]]
        identity = task.get(role)
        if (
            type(payload.get("attempt")) is not int
            or payload["attempt"] != task["attempt"]
            or not isinstance(identity, dict)
            or payload.get(role) != identity
        ):
            raise LifecycleError(_MISMATCH, "Linked source differs from the committed attempt")
        require_artifact_identity(root, identity, label=f"linked task {role}")
        phases.append((phase, event["operationId"]))
    count = {"RUNNING": 1, "VERIFYING": 2, "ACCEPTED": 3}[task["status"]]
    if [phase for phase, _ in phases] != ["pre-launch", "post-attempt", "pre-acceptance"][:count]:
        raise LifecycleError(_MISMATCH, "Committed transitions differ from the linked task status")
    return phases


@contextmanager
def hold_product_root(root: Path, state: dict[str, Any], task: dict[str, Any]) -> Iterator[Path]:
    """Select ownership context after validating the result against its attempt."""
    with hold_attempt_source_worktree(root, state, task) as source:
        yield root if source is None else source.root


def capture_attempt_product(root: Path, state: dict[str, Any], task: dict[str, Any]) -> dict[str, Any] | None:
    with hold_attempt_source_worktree(root, state, task) as source:
        if source is None:
            return None
        snapshot = capture_linked_task_product(source, task["writes"])
        validate_task_write_scope(
            state,
            task,
            {},
            changed_files=snapshot["allChangedFiles"],
            include_plan_scope=True,
            repository_root=source.root,
            protected_only=True,
        )
    return snapshot


def _require_frozen_write_policy(state: dict[str, Any], manifest: dict[str, Any]) -> None:
    policy = state.get("writePolicy")
    if not isinstance(policy, dict) or not _matches_write_policy(policy, manifest):
        raise LifecycleError("task-snapshot-artifact-binding", "Workflow write policy differs from the frozen manifest")
    _require_task_policies(state, manifest)


def _require_task_policies(state: dict[str, Any], manifest: dict[str, Any]) -> None:
    planned = {item["id"]: item for item in manifest["workstreams"]}
    for task in state["tasks"]:
        if (
            task["id"] not in planned
            or task.get("writes") != planned[task["id"]].get("writes")
            or not _matches_write_policy(task, planned[task["id"]])
        ):
            raise LifecycleError("task-snapshot-artifact-binding", "Task write policy differs from the frozen manifest")


def _matches_write_policy(observed: dict[str, Any], planned: dict[str, Any]) -> bool:
    return all(observed.get(field, []) == planned.get(field, []) for field in _WRITE_POLICY_FIELDS)


def _require_source_start_binding(
    state: dict[str, Any],
    task: dict[str, Any],
    binding: dict[str, Any],
    start: dict[str, Any],
) -> None:
    expected = {
        "schemaVersion": "agent-task-source-worktree-binding.v1",
        **{key: state[key] for key in ("runId", "packageId", "planRevision", "planDigest")},
        "taskId": task["id"],
        "attempt": task["attempt"],
        "operationId": start["operationId"],
        "stateRevision": start["stateRevision"],
        "baseline": state["sourceRevision"],
        "writesDigest": canonical_digest(task["writes"]),
    }
    source_path = binding.get("sourceRoot")
    payload = start["payload"]
    if (
        any(binding.get(key) != value for key, value in expected.items())
        or payload.get(_DIGEST) != canonical_digest(binding)
        or type(payload.get("attempt")) is not int
        or payload.get("attempt") != task["attempt"]
        or payload.get("planDigest") != expected["planDigest"]
        or payload.get("sourceRevision") != expected["baseline"]
        or not isinstance(source_path, str)
        or not Path(source_path).is_absolute()
    ):
        raise LifecycleError(_MISMATCH, "Linked source binding differs from the native start")


def _source_identity(source: LinkedGitSource) -> dict[str, Any]:
    return {
        "sourceRoot": source.root.as_posix(),
        "gitDirectory": source.git_directory.as_posix(),
        "commonDirectory": source.common_directory.as_posix(),
        "rootIdentity": list(source.root_identity),
        "gitDirectoryIdentity": list(source.git_directory_identity),
        "commonDirectoryIdentity": list(source.common_directory_identity),
    }


def _require_current_source(source: LinkedGitSource, binding: dict[str, Any]) -> None:
    if any(binding.get(key) != value for key, value in _source_identity(source).items()):
        raise LifecycleError(_MISMATCH, "Linked source checkout identity changed since native start")
    _require_source_pins(source, binding)


def _require_source_pins(source: LinkedGitSource, binding: dict[str, Any]) -> None:
    if binding.get("gitMetaPins") != capture_git_meta_pins(source.root):
        raise LifecycleError(_MISMATCH, "Linked source Git metadata changed since native start")


def _plan_was_adopted(state: dict[str, Any]) -> bool:
    return any(op.get("eventType") == "plan-adopted" for op in state["operationLedger"].values())


def _require_product_inventory(state: dict[str, Any], files: set[str]) -> None:
    if state.get("manifestPath") not in files and _plan_was_adopted(state):
        raise LifecycleError("plan-manifest-identity-mismatch", "Adopted manifest is outside the verified inventory")


def _protected_product_paths(state: dict[str, Any], manifest: dict[str, Any], frozen: set[str]) -> set[str]:
    """Identify controller destinations before reading any product bytes."""
    storage = state["storage"]["root"]
    paths = {storage.removesuffix(".storage"), storage, state["eventLog"], state["manifestPath"]}
    paths.update(frozen)
    package = manifest["package"]
    paths.add(package["planArtifactRoot"].rstrip("/") + "/plan.lock.json")
    if not isinstance(package.get("artifactRoot"), str) or not package["artifactRoot"].rstrip("/"):
        raise LifecycleError("task-snapshot-artifact-binding", "Invalid task artifact root")
    directory = package["artifactRoot"].rstrip("/") + "/workflow/task-packets"
    paths.add(f"{directory}/index.json")
    for owner in state["tasks"]:
        paths.add(f"{directory}/{owner['id']}.task-packet.json")
        for role in _object(owner.get("artifactPaths")):
            paths.add(artifact_path(owner, role, owner.get("attempt", 0)))
        for gate in owner.get("controllerGates", []):
            if isinstance(gate.get("receiptPath"), str):
                paths.add(gate["receiptPath"])
    return paths


def require_release_receipt_destination(root: Path, state: dict[str, Any], path: str, outputs: set[str]) -> None:
    from agent_lifecycle.contracts.ownership_paths import is_under_authority_path

    manifest, files = _verified_inventory(root, state, state["packetSet"])
    _require_product_inventory(state, files)
    for reserved in _protected_product_paths(state, manifest, files) | outputs:
        if is_under_authority_path(path, reserved, operation_root=root) or is_under_authority_path(
            reserved, path, operation_root=root
        ):
            raise LifecycleError("release-receipt-conflict", "Release receipt overlaps a controller artifact")


def verified_release_paths(
    root: Path,
    state_path: Path,
    state: dict[str, Any],
    receipt: dict[str, Any] | None,
    candidates: set[str],
) -> dict[str, str | None]:
    """Exclude only verified controller outputs from ignored release candidates."""
    from agent_lifecycle.contracts.workflow_storage import verified_storage_paths

    proofs = verified_snapshot_paths(root, state_path, state, candidates)
    if any(path.startswith(state["storage"]["root"] + "/objects/") for path in candidates):
        proofs.update(dict.fromkeys(candidates & verified_storage_paths(root, state)))
    for task in state["tasks"]:
        if task["status"] != "ACCEPTED":
            continue
        for role in ("result", "review"):
            ref = task.get(role)
            if isinstance(ref, dict) and ref.get("path") in candidates:
                path = artifact_path(task, role, task["attempt"])
                if path == ref["path"]:
                    require_artifact_identity(root, ref, label=f"accepted task {role}")
                    proofs[path] = ref["sha256"]
    if receipt is not None:
        name = receipt["path"]
        if name not in candidates or name in proofs:
            raise LifecycleError("release-receipt-conflict", "Release receipt must be a distinct ignored output")
        require_artifact_identity(root, receipt, label="release-full validation receipt")
        proofs[name] = receipt["sha256"]
    return proofs


def _verified_commit_path(
    root: Path, state: dict[str, Any], task: dict[str, Any], events: dict[str, dict[str, Any]]
) -> str:
    start = current_task_starts(events).get(task["id"])
    payload = start["payload"] if start else {}
    expected = artifact_path(task, "result", task["attempt"])
    if (
        start is None
        or type(payload.get("attempt")) is not int
        or payload["attempt"] != task["attempt"]
        or any(payload.get(key) != state[key] for key in ("planDigest", "sourceRevision"))
        or task.get("result", {}).get("path") != expected
    ):
        raise LifecycleError("runtime-binding-mismatch", "Result does not belong to the current attempt")
    _committed_phases(root, task, events, start)
    return expected


def capture_task_product(
    root: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    snapshot_path: Path | None = None,
    read_pending: Callable[[set[str]], tuple[str, str, dict[str, Any] | None] | None] | None = None,
) -> dict[str, Any]:
    from agent_lifecycle.changesets import capture_task_change_set

    verifying = task.get("status") == "VERIFYING"
    if verifying and (
        state.get("schemaVersion") != WORKFLOW_STATE_V7
        or "sourceWorktreeBinding" in task
        or not task_result_freshness_required(state)
    ):
        snapshot_path = None
    verified_plan = _check_snapshot_plan(root, state, task) if snapshot_path is not None else None
    linked = capture_attempt_product(root, state, task)
    if linked is not None:
        return linked
    baseline = str(state.get("sourceRevision") or "")
    writes = [path for path in task.get("writes", []) if isinstance(path, str)]
    if state.get("schemaVersion") == WORKFLOW_STATE_V7 and task_result_freshness_required(state):
        from agent_lifecycle.changesets.snapshot import capture_managed_task_change_set

        if not state.get("manifestPath"):
            raise LifecycleError("task-snapshot-authority-incomplete", "Adopted manifest is required")
        plan = verified_plan or _verified_inventory(root, state, state["packetSet"])
        _require_product_inventory(state, plan[1])
        verify = None
        if snapshot_path is not None:
            commit = partial(_verified_commit_path, root, state, task) if verifying else None
            verify = partial(verified_snapshot_paths, root, snapshot_path, state, verify_commit=commit)
        return capture_managed_task_change_set(
            root,
            baseline=baseline,
            write_paths=writes,
            protected_paths=_protected_product_paths(state, *plan),
            verified_ignored=verify,
            read_pending=read_pending,
        )
    return capture_task_change_set(root, baseline=baseline, write_paths=writes)


def _check_snapshot_plan(
    root: Path, state: dict[str, Any], task: dict[str, Any]
) -> tuple[dict[str, Any], set[str]] | None:
    """Check an adopted v7 plan before returning a task snapshot."""
    if state.get("schemaVersion") != WORKFLOW_STATE_V7:
        return None
    adopted = _plan_was_adopted(state)
    if not adopted and not {"manifestPath", "packetSet"}.intersection(state):
        return None
    from agent_lifecycle.contracts.workflow_continuation_batch_schemas import is_sha256_digest
    from agent_lifecycle.workflow.runtime_ownership import require_snapshot_packets

    path = state.get("manifestPath")
    binding = state.get("packetSet")
    if (
        not isinstance(path, str)
        or not path
        or not isinstance(binding, dict)
        or not all(is_sha256_digest(binding.get(key)) for key in ("manifestDigest", "packetSetHash", "planLockSha256"))
    ):
        raise LifecycleError("task-snapshot-authority-incomplete", "Snapshot requires the adopted plan and packet set")
    manifest, files = _verified_inventory(root, state, binding)
    _require_product_inventory(state, files)
    require_snapshot_packets(root, state, task, manifest, adopted=adopted)
    return manifest, files


def archive_attempt_source(
    root: Path, state: dict[str, Any], task: dict[str, Any]
) -> tuple[dict[str, Any], AuthorityAppendInput | None]:
    if "sourceWorktreeBinding" not in task:
        return {}, None
    binding = task["sourceWorktreeBinding"]
    journal = root / normalize_repo_path(state["eventLog"], label="eventLog")
    with hold_review_journal(root, journal, state) as (events, expected):
        start = current_task_starts(events).get(task["id"])
        if start is None or not isinstance(binding, dict):
            raise LifecycleError(_MISMATCH, "Linked attempt archive requires its native start")
        _require_source_start_binding(state, task, binding, start)
    return {
        _DIGEST: canonical_digest(binding),
        "planDigest": state["planDigest"],
        "sourceRevision": state["sourceRevision"],
    }, expected
