"""Bounded Git-backed evidence for task result freshness."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from agent_lifecycle.changesets.git import GIT_TIMEOUT_SECONDS, changed_files, changed_path_inventory, resolve_revision
from agent_lifecycle.changesets.git_io import BoundedProcess, run_bounded_command
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.authority_io import (
    AuthorityDescendantMissing,
    hold_authority_parent,
    read_held_authority_bytes,
)
from agent_lifecycle.contracts.ownership_paths import (
    is_under_authority_path,
    normalize_authority_path,
    observed_authority_paths,
    ownership_comparisons,
)
from agent_lifecycle.contracts.paths import normalize_repo_path, read_stable_repository_file

MAX_CHANGED_FILES = 10_000
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_GIT_OBJECT_BYTES = MAX_FILE_BYTES


def task_changed_paths(root: Path, *, baseline: str) -> list[str]:
    """Bound the shared Git inventory before matching task ownership."""
    paths = changed_files(root, base=baseline)
    require_changed_file_limit(len(paths))
    return paths


def capture_task_change_set(
    repository_root: Path,
    *,
    baseline: str,
    write_paths: list[str],
) -> dict[str, Any]:
    """Build canonical task-scoped file evidence against a frozen commit."""

    root = repository_root.resolve()
    baseline_sha = resolve_revision(root, baseline, label="task result baseline")
    return capture_selected_task_change_set(root, baseline_sha, write_paths, changed_files(root, base=baseline_sha))


_PendingResult = tuple[str, str, dict[str, Any] | None]


def _current_pending_path(value: _PendingResult | None, snapshot: dict[str, Any]) -> str | None:
    if value is None or value[2] is None:
        return None
    try:
        require_current_task_change_set(value[2], snapshot)
    except LifecycleError:
        return None
    return value[0]


def require_product_separation(root: Path, write_paths: list[str], protected_paths: set[str]) -> None:
    """Apply the same path boundaries before launch and at capture."""
    for prefix in write_paths:
        for path in protected_paths:
            if is_under_authority_path(path, prefix, operation_root=root) or is_under_authority_path(
                prefix, path, operation_root=root
            ):
                raise LifecycleError("task-snapshot-runtime-overlap", "Task writes overlap controller paths")


def capture_managed_task_change_set(
    repository_root: Path,
    *,
    baseline: str,
    write_paths: list[str],
    protected_paths: set[str],
    verified_ignored: Callable[[set[str]], dict[str, str | None]] | None = None,
    read_pending: Callable[[set[str]], _PendingResult | None] | None = None,
) -> dict[str, Any]:
    """Keep every observed product visible unless the caller proves controller ownership."""
    root = repository_root.resolve()
    sha = resolve_revision(root, baseline, label="task result baseline")
    require_product_separation(root, write_paths, protected_paths)
    inventory = changed_path_inventory(root, base=sha)
    ordinary = changed_files(root, base=sha)
    complete = sorted(set(inventory.tracked) | set(inventory.untracked) | set(ordinary))
    ignored_candidates: set[str] = set()
    verified_before: dict[str, str | None] = {}
    if verified_ignored is not None:
        require_changed_file_limit(len(complete))
        ignored_candidates = set(inventory.untracked) - set(ordinary) - set(inventory.tracked)
        verified_before = verified_ignored(ignored_candidates)
    pending = read_pending(ignored_candidates) if read_pending else None
    snapshot = capture_selected_task_change_set(root, sha, write_paths, complete)
    if verified_ignored is not None and verified_ignored(ignored_candidates) != verified_before:
        raise LifecycleError("task-snapshot-runtime-changed", "Repository changed during task capture")
    if inventory != changed_path_inventory(root, base=sha) or ordinary != changed_files(root, base=sha):
        raise LifecycleError("task-snapshot-runtime-changed", "Repository changed during task capture")
    if read_pending and read_pending(ignored_candidates) != pending:
        raise LifecycleError("task-snapshot-runtime-changed", "Pending result changed during capture")
    current = _current_pending_path(pending, snapshot)
    if current is not None:
        ignored_candidates.discard(current)
    visible = sorted(
        set(ordinary)
        | set(inventory.tracked)
        | set(snapshot["changedFiles"])
        | (ignored_candidates - verified_before.keys())
    )
    return {**snapshot, "allChangedFiles": visible, "repositoryChangedFileCount": len(visible)}


def _release_identities(root: Path, paths: list[str]) -> list[tuple[int, ...] | None]:
    """Detect changes across both controller verification and product reads."""
    identities: list[tuple[int, ...] | None] = []
    for path in paths:
        candidate = root / path
        _reject_parent_symlinks(root, candidate)
        try:
            identities.append(_stat_identity(candidate.lstat()))
        except FileNotFoundError:
            identities.append(None)
        except OSError as exc:
            raise LifecycleError("release-full-validation-tree-race", "Release path changed during capture") from exc
    return identities


def capture_release_change_set(
    repository_root: Path,
    *,
    baseline: str,
    write_paths: list[str],
    verified_ignored: Callable[[set[str]], dict[str, str | None]],
) -> dict[str, Any]:
    """Hash the complete release tree, retaining all tracked, ordinary and task-owned paths."""
    root = repository_root.resolve()
    sha = resolve_revision(root, baseline, label="release baseline")
    inventory = changed_path_inventory(root, base=sha)
    ordinary = changed_files(root, base=sha)
    complete = sorted(set(inventory.tracked) | set(inventory.untracked) | set(ordinary))
    require_changed_file_limit(len(complete))
    observed_authority_paths(complete, operation_root=root)
    writes = [normalize_authority_path(path, label="task write path") for path in write_paths]
    ignored = set(inventory.untracked) - set(ordinary) - set(inventory.tracked)
    candidates = {
        path
        for path in ignored
        if not any(
            is_under_authority_path(path, prefix, operation_root=root)
            or is_under_authority_path(prefix, path, operation_root=root)
            for prefix in writes
        )
    }
    identities = _release_identities(root, complete)
    proofs = verified_ignored(candidates)
    visible = [path for path in complete if path not in candidates or path not in proofs]
    current = capture_selected_task_change_set(root, sha, visible, visible)
    if (
        current["changedFiles"] != visible
        or [entry["path"] for entry in current["entries"]] != visible
        or verified_ignored(candidates) != proofs
        or inventory != changed_path_inventory(root, base=sha)
        or ordinary != changed_files(root, base=sha)
        or any(
            _current_entry(root, entry["path"]) != {k: v for k, v in entry.items() if k != "path"}
            for entry in current["entries"]
        )
        or _release_identities(root, complete) != identities
    ):
        raise LifecycleError("release-full-validation-tree-race", "Release inputs changed during capture")
    return current


def _in_write_scope(
    root: Path, path: str, authority: list[str], expected_root_identity: tuple[int, int] | None
) -> bool:
    if expected_root_identity is not None:
        return any(
            is_under_authority_path(path, prefix, operation_root=root, expected_root_identity=expected_root_identity)
            for prefix in authority
        )
    with ownership_comparisons(root) as compare:
        return any(compare(path, prefix) for prefix in authority)


def capture_selected_task_change_set(
    root: Path,
    baseline_sha: str,
    write_paths: list[str],
    all_changed: list[str],
    *,
    expected_root_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Hash an inventory selected by the owning entry point."""

    authority = [normalize_authority_path(path, label="task write path") for path in write_paths]
    require_changed_file_limit(len(all_changed))
    all_changed = observed_authority_paths(
        all_changed,
        operation_root=root,
        expected_root_identity=expected_root_identity,
    )
    scoped = (
        all_changed
        if authority == all_changed
        else [path for path in all_changed if _in_write_scope(root, path, authority, expected_root_identity)]
    )
    transitions: list[dict[str, Any]] = []
    current_entries: list[dict[str, Any]] = []
    total_bytes = 0
    baselines = read_baseline_entries(root, baseline_sha, scoped)
    for path in scoped:
        normalized = normalize_repo_path(path, label="changed file")
        before = baselines[normalized]
        current = (
            _current_entry(root, normalized)
            if expected_root_identity is None
            else read_bound_product_entry(root, normalized, expected_root_identity)
        )
        total_bytes += int(before.get("bytes", 0)) + int(current.get("bytes", 0))
        if total_bytes > MAX_TOTAL_BYTES:
            raise LifecycleError(
                "task-snapshot-byte-limit",
                "task snapshot content exceeds the total byte limit",
                {"bytes": total_bytes, "maxBytes": MAX_TOTAL_BYTES},
            )
        transitions.append({"path": normalized, "baseline": before, "current": current})
        current_entries.append({"path": normalized, **current})
    file_set = {"schemaVersion": "agent-task-file-set.v1", "paths": scoped}
    diff = {"schemaVersion": "agent-task-diff-evidence.v1", "entries": transitions}
    snapshot = {"schemaVersion": "agent-task-content-snapshot.v1", "entries": current_entries}
    return {
        "schemaVersion": "agent-task-change-set-evidence.v1",
        "provider": "git-worktree-v2",
        "baselineSha": baseline_sha,
        "changedFiles": scoped,
        "allChangedFiles": all_changed,
        "entries": current_entries,
        "fileSetHash": canonical_digest(file_set),
        "diffHash": canonical_digest(diff),
        "snapshotHash": canonical_digest(snapshot),
        "changedFileCount": len(scoped),
        "repositoryChangedFileCount": len(all_changed),
        "contentBytes": total_bytes,
    }


def require_changed_file_limit(count: int) -> None:
    if count > MAX_CHANGED_FILES:
        raise LifecycleError(
            "task-snapshot-file-limit",
            "changed file count exceeds the task snapshot limit",
            {"count": count, "maxFiles": MAX_CHANGED_FILES},
        )


def require_current_task_change_set(
    result: dict[str, Any],
    evidence: dict[str, Any],
) -> None:
    """Require a task result to describe the current bounded snapshot exactly."""

    claimed_paths = result.get("changedFiles")
    if claimed_paths != evidence["changedFiles"]:
        raise LifecycleError(
            "task-result-stale-file-set",
            "task result changedFiles do not match the current task-scoped Git snapshot",
            {"expected": evidence["changedFiles"], "actual": claimed_paths},
        )
    change_set = result.get("changeSet")
    if not isinstance(change_set, dict):
        raise LifecycleError("task-result-change-set-missing", "task result changeSet is required")
    expected = {
        "schemaVersion": "agent-task-change-set-claim.v1",
        "provider": evidence["provider"],
        "baselineSha": evidence["baselineSha"],
        "fileSetHash": evidence["fileSetHash"],
        "diffHash": evidence["diffHash"],
        "snapshotHash": evidence["snapshotHash"],
    }
    mismatches = {
        key: {"expected": value, "actual": change_set.get(key)}
        for key, value in expected.items()
        if change_set.get(key) != value
    }
    if mismatches:
        raise LifecycleError(
            "task-result-stale-snapshot",
            "task result changeSet does not match the current repository snapshot",
            {"mismatches": mismatches},
        )


def _baseline_entry(root: Path, baseline_sha: str, path: str) -> dict[str, Any]:
    """Retain the established single-entry extension point over one batch."""
    return _baseline_entries(root, baseline_sha, [path])[path]


def _path_batches(paths: list[str], *, byte_limit: int = 16_384) -> Iterator[list[str]]:
    """Keep argv bounded on Windows as well as POSIX; no per-file worker."""
    batch: list[str] = []
    size = 0
    for path in paths:
        cost = len(path.encode("utf-8")) + 3
        if batch and (len(batch) >= 128 or size + cost > byte_limit):
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += cost
    if batch:
        yield batch


def require_visible_writes(root: Path, writes: list[str]) -> None:
    """Legacy snapshots cannot bind untracked outputs excluded by Git."""
    paths = sorted({normalize_authority_path(path, label="task write path") for path in writes})
    require_changed_file_limit(len(paths))
    deadline = time.monotonic() + GIT_TIMEOUT_SECONDS
    # Fit a multi-path request in one pipe write. A longer single path
    # produces no response until Git receives its terminating NUL.
    for batch in _path_batches(paths, byte_limit=1024):
        data = b"".join(path.encode("utf-8") + b"\0" for path in batch)
        try:
            with BoundedProcess(
                ["git", "check-ignore", "--stdin", "-z"],
                cwd=root,
                deadline=deadline,
                max_stdout_bytes=len(data),
                writable=True,
                isolate_git_environment=True,
            ) as process:
                for offset in range(0, len(data), 1024):
                    process.write_request(data[offset : offset + 1024])
                process.write_request(None)
                output = process.stdout.read_all()
                status = process.wait()
        except (OSError, LifecycleError) as exc:
            raise LifecycleError("task-write-visibility-unavailable", "Cannot verify Git ignore rules") from exc
        if status == 1 and not output:
            continue
        ignored = set(output.split(b"\0")[:-1])
        blocked = [path for path in batch if path.encode("utf-8") in ignored]
        if status != 0 or not blocked or output != b"".join(path.encode("utf-8") + b"\0" for path in blocked):
            raise LifecycleError("task-write-visibility-unavailable", "Unexpected Git ignore response")
        raise LifecycleError(
            "task-write-not-observable",
            "Declared task writes are ignored by this Git snapshot. Use a visible output or a managed v7 workflow.",
            {"paths": blocked},
        )


def read_baseline_entries(root: Path, baseline_sha: str, paths: list[str]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {
        path: {"kind": "missing", "mode": None, "sha256": None, "bytes": 0} for path in paths
    }
    objects: dict[str, tuple[str, str, int]] = {}
    for batch in _path_batches(paths):
        output = _git_bytes(
            root,
            ["git", "ls-tree", "-l", "-z", baseline_sha, "--", *batch],
            max_bytes=8192 * len(batch),
            label="baseline tree entry",
        )
        for row in output.split(b"\0"):
            if row:
                path, metadata = _parse_baseline_row(root, row, set(batch))
                if path in objects:
                    raise LifecycleError("task-snapshot-git-shape", "Git returned an ambiguous baseline tree entry")
                objects[path] = metadata
    if objects:
        entries.update(_read_baseline_blobs(root, objects))
    return entries


def _parse_baseline_row(root: Path, row: bytes, requested: set[str]) -> tuple[str, tuple[str, str, int]]:
    try:
        metadata, raw_path = row.split(b"\t", 1)
        mode, object_type, object_id, raw_size = metadata.decode("ascii").split()
        path = raw_path.decode("utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError) as exc:
        raise LifecycleError("task-snapshot-git-shape", "Git returned an invalid baseline tree entry") from exc
    if path not in requested:
        raise LifecycleError("task-snapshot-git-shape", "Git returned an ambiguous baseline tree entry")
    if object_type != "blob" or mode not in {"100644", "100755", "120000"}:
        raise LifecycleError("task-snapshot-unsupported-entry", "baseline contains an unsupported task entry")
    if len(object_id) not in (40, 64) or any(value not in "0123456789abcdef" for value in object_id):
        raise LifecycleError("task-snapshot-git-shape", "Git returned an invalid baseline tree entry")
    if raw_size == "BAD":
        # Preserve the established typed missing-object failure. This early
        # diagnostic stays within the complete-call process bound.
        _git_object_data(root, object_id)
    try:
        size = int(raw_size)
    except ValueError as exc:
        raise LifecycleError("task-snapshot-git-shape", "Git returned an invalid baseline blob size") from exc
    if size < 0 or size > MAX_GIT_OBJECT_BYTES:
        raise LifecycleError(
            "task-snapshot-byte-limit",
            "baseline blob exceeds the snapshot file limit",
            {"bytes": size, "maxBytes": MAX_GIT_OBJECT_BYTES},
        )
    return path, (mode, object_id, size)


def _read_baseline_blobs(root: Path, objects: dict[str, tuple[str, str, int]]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    try:
        with BoundedProcess(
            ["git", "cat-file", "--batch"],
            cwd=root,
            deadline=time.monotonic() + GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=MAX_TOTAL_BYTES + 257 * len(objects),
            writable=True,
            isolate_git_environment=True,
        ) as transport:
            for path, (mode, object_id, size) in objects.items():
                transport.write_request(object_id.encode("ascii") + b"\n")
                header = transport.stdout.readline(256)
                expected = f"{object_id} blob {size}\n".encode("ascii")
                if header != expected:
                    if not header and transport.wait() != 0:
                        raise LifecycleError("task-snapshot-git-failed", "baseline blob: Git command failed")
                    raise LifecycleError("task-snapshot-git-shape", "Git baseline blob size changed during snapshot")
                digest = hashlib.sha256()
                remaining = size
                while remaining:
                    data = transport.stdout.read(min(65_536, remaining))
                    if not data:
                        raise LifecycleError(
                            "task-snapshot-git-shape", "Git baseline blob size changed during snapshot"
                        )
                    digest.update(data)
                    remaining -= len(data)
                if transport.stdout.read(1) != b"\n":
                    raise LifecycleError("task-snapshot-git-shape", "Git baseline blob size changed during snapshot")
                entries[path] = {
                    "kind": "symlink" if mode == "120000" else "file",
                    "mode": mode,
                    "sha256": digest.hexdigest(),
                    "bytes": size,
                }
            transport.write_request(None)
            if transport.stdout.read_all():
                raise LifecycleError("task-snapshot-git-shape", "Git returned trailing baseline blob data")
            if transport.wait() != 0:
                raise LifecycleError("task-snapshot-git-failed", "baseline blob: Git command failed")
    except LifecycleError as exc:
        if exc.code.startswith("bounded-process-"):
            code = (
                "task-snapshot-byte-limit" if exc.code == "bounded-process-output-limit" else "task-snapshot-git-failed"
            )
            raise LifecycleError(code, "baseline blob: Git transport failed closed") from exc
        raise
    except OSError as exc:
        raise LifecycleError("task-snapshot-git-failed", "baseline blob: Git command failed") from exc
    return entries


def _link_bytes(path: Path | str, *, dir_fd: int | None = None) -> bytes:
    # Path.readlink() normalizes the stored target, losing components such as "./".
    return os.fsencode(os.readlink(path, dir_fd=dir_fd))


def _current_entry(root: Path, path: str) -> dict[str, Any]:
    candidate = root.joinpath(*path.split("/"))
    _reject_parent_symlinks(root, candidate)
    try:
        before = candidate.lstat()
    except FileNotFoundError:
        return {"kind": "missing", "mode": None, "sha256": None, "bytes": 0}
    except OSError as exc:
        raise LifecycleError("task-snapshot-read-failed", "failed to inspect a changed file") from exc
    if stat.S_ISLNK(before.st_mode):
        try:
            target = _link_bytes(candidate)
            after = candidate.lstat()
        except OSError as exc:
            raise LifecycleError("task-snapshot-read-race", "changed symlink changed during snapshot") from exc
        if _stat_identity(before) != _stat_identity(after):
            raise LifecycleError("task-snapshot-read-race", "changed symlink changed during snapshot")
        return {
            "kind": "symlink",
            "mode": "120000",
            "sha256": hashlib.sha256(target).hexdigest(),
            "bytes": len(target),
        }
    if not stat.S_ISREG(before.st_mode):
        raise LifecycleError("task-snapshot-unsupported-entry", "changed path is not a regular file or symlink")
    data = read_stable_repository_file(root, path, max_bytes=MAX_FILE_BYTES, label="changed task file")
    try:
        after = candidate.lstat()
    except OSError as exc:
        raise LifecycleError("task-snapshot-read-race", "changed file changed during snapshot") from exc
    if _stat_identity(before) != _stat_identity(after):
        raise LifecycleError("task-snapshot-read-race", "changed file changed during snapshot")
    return {
        "kind": "file",
        "mode": "100755" if before.st_mode & stat.S_IXUSR else "100644",
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def read_bound_product_entry(
    root: Path,
    path: str,
    expected_root_identity: tuple[int, int],
    *,
    contained_symlinks: bool = False,
) -> dict[str, Any]:
    """Read an entry only through a directory descended from the verified source."""

    try:
        with hold_authority_parent(
            root / path,
            root=root,
            expected_authority_identity=expected_root_identity,
        ) as (parent, leaf):
            try:
                before = parent.stat_child(leaf)
            except FileNotFoundError:
                return {"kind": "missing", "mode": None, "sha256": None, "bytes": 0}
            try:
                if stat.S_ISLNK(before.st_mode):
                    directory_path = parent.path / leaf
                    data = _link_bytes(leaf, dir_fd=parent.fd) if parent.fd is not None else _link_bytes(directory_path)
                    if contained_symlinks and not directory_path.resolve(strict=True).is_relative_to(root):
                        raise LifecycleError("evidence-subject-mismatch", "source symlink escapes repository")
                    kind, mode = "symlink", "120000"
                elif stat.S_ISREG(before.st_mode):
                    data = read_held_authority_bytes(parent, leaf, before, max_bytes=MAX_FILE_BYTES)
                    kind, mode = "file", "100755" if before.st_mode & stat.S_IXUSR else "100644"
                else:
                    raise LifecycleError(
                        "task-snapshot-unsupported-entry", "changed path is not a regular file or symlink"
                    )
                after = parent.stat_child(leaf)
            except OSError as exc:
                raise LifecycleError("task-snapshot-read-race", "changed file changed during snapshot") from exc
            if _stat_identity(before) != _stat_identity(after):
                raise LifecycleError("task-snapshot-read-race", "changed file changed during snapshot")
            return {"kind": kind, "mode": mode, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    except AuthorityDescendantMissing:
        return {"kind": "missing", "mode": None, "sha256": None, "bytes": 0}
    except FileNotFoundError as exc:
        raise LifecycleError("task-snapshot-read-race", "Source authority changed during snapshot") from exc


def _git_bytes(root: Path, argv: list[str], *, max_bytes: int, label: str) -> bytes:
    try:
        completed = run_bounded_command(
            argv,
            cwd=root,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=max_bytes,
            isolate_git_environment=True,
        )
    except LifecycleError as exc:
        code = "task-snapshot-byte-limit" if exc.code == "bounded-process-output-limit" else "task-snapshot-git-failed"
        raise LifecycleError(code, f"{label}: Git transport failed closed", {"maxBytes": max_bytes}) from exc
    except OSError as exc:
        raise LifecycleError("task-snapshot-git-failed", f"{label}: Git command failed") from exc
    if completed.returncode != 0:
        raise LifecycleError(
            "task-snapshot-git-failed",
            f"{label}: Git command failed",
            {"exitCode": completed.returncode},
        )
    return completed.stdout


def _git_object_data(root: Path, object_id: str) -> bytes:
    raw_size = _git_bytes(
        root,
        ["git", "cat-file", "-s", object_id],
        max_bytes=128,
        label="baseline blob size",
    )
    try:
        size = int(raw_size.strip())
    except ValueError as exc:
        raise LifecycleError("task-snapshot-git-shape", "Git returned an invalid baseline blob size") from exc
    if size < 0 or size > MAX_GIT_OBJECT_BYTES:
        raise LifecycleError(
            "task-snapshot-byte-limit",
            "baseline blob exceeds the snapshot file limit",
            {"bytes": size, "maxBytes": MAX_GIT_OBJECT_BYTES},
        )
    data = _git_bytes(
        root,
        ["git", "cat-file", "blob", object_id],
        max_bytes=MAX_GIT_OBJECT_BYTES,
        label="baseline blob",
    )
    if len(data) != size:
        raise LifecycleError("task-snapshot-git-shape", "Git baseline blob size changed during snapshot")
    return data


def _reject_parent_symlinks(root: Path, candidate: Path) -> None:
    current = candidate.parent
    while current != root:
        if current.is_symlink():
            raise LifecycleError("task-snapshot-path-symlink", "changed path has a symlinked parent")
        if current.parent == current:
            raise LifecycleError("task-snapshot-path-outside-root", "changed path escapes the repository root")
        current = current.parent


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


__all__ = ["capture_task_change_set", "read_baseline_entries", "require_current_task_change_set"]


# Compatibility for existing internal consumers.
_baseline_entries = read_baseline_entries
