"""Git-backed changed-file discovery."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agent_lifecycle.changesets.git_io import run_bounded_command
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.paths import normalize_git_revision, normalize_repo_path

MAX_GIT_OUTPUT_BYTES = 16 * 1024 * 1024
GIT_TIMEOUT_SECONDS = 30.0
_WORKTREE_GIT = ("git", "--git-dir=.git", "--work-tree=.")


@dataclass(frozen=True)
class GitPathInventory:
    tracked: tuple[str, ...]
    untracked: tuple[str, ...]


def changed_path_inventory(cwd: Path, *, base: str | None = None) -> GitPathInventory:
    """Inventory changed paths from the repository root, including Git-ignored paths."""
    tracked, untracked = _collect_changed_paths(cwd, base=base, authoritative=True)
    untracked_paths = set(untracked)
    untracked_paths.difference_update(tracked)
    return GitPathInventory(tuple(_normalized_sorted(tracked)), tuple(_normalized_sorted(untracked_paths)))


def changed_files(cwd: Path, *, base: str | None = None) -> list[str]:
    """List changed paths using Git's standard untracked ignore rules."""
    tracked, untracked = _collect_changed_paths(cwd, base=base, authoritative=False)
    tracked.update(untracked)
    return _normalized_sorted(tracked)


def _collect_changed_paths(cwd: Path, *, base: str | None, authoritative: bool) -> tuple[set[str], list[str]]:
    git_argv = _WORKTREE_GIT if authoritative else ("git",)
    diff = [*git_argv, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z"]
    if base is not None:
        revision = _resolve_revision(cwd, base, label="base", git_argv=git_argv)
        tracked = set(_git_paths(cwd, [*diff, "--end-of-options", revision, "--"]))
    else:
        tracked = set(_git_paths(cwd, [*diff, "--"]))
        tracked.update(_git_paths(cwd, [*diff, "--cached", "--"]))
    others = [*git_argv, "ls-files", "--others"]
    if not authoritative:
        others.append("--exclude-standard")
    return tracked, _git_paths(cwd, [*others, "-z"])


def _normalized_sorted(paths: set[str]) -> list[str]:
    return sorted(normalize_repo_path(path) for path in paths)


def resolve_revision(cwd: Path, revision: str, *, label: str = "revision") -> str:
    return _resolve_revision(cwd, revision, label=label, git_argv=("git",))


def _resolve_revision(cwd: Path, revision: str, *, label: str, git_argv: tuple[str, ...]) -> str:
    value = normalize_git_revision(revision, label=label)
    try:
        completed = run_bounded_command(
            [*git_argv, "rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}"],
            cwd=cwd,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=128,
            isolate_git_environment=True,
        )
    except (OSError, LifecycleError) as exc:
        raise LifecycleError("invalid-git-revision", f"{label}: revision cannot be resolved") from exc
    resolved = completed.stdout.strip().splitlines()
    if completed.returncode or len(resolved) != 1 or len(resolved[0]) not in (40, 64):
        raise LifecycleError("invalid-git-revision", f"{label}: revision cannot be resolved")
    try:
        value = resolved[0].decode("ascii")
    except UnicodeDecodeError as exc:
        raise LifecycleError("invalid-git-revision", f"{label}: revision cannot be resolved") from exc
    if any(char not in "0123456789abcdef" for char in value):
        raise LifecycleError("invalid-git-revision", f"{label}: revision cannot be resolved")
    return value


def _git_path_failure(exc: LifecycleError) -> LifecycleError:
    code = "git-output-limit" if exc.code == "bounded-process-output-limit" else "git-command-failed"
    error = LifecycleError(code, "Git changed-file command failed closed")
    if exc.code == "bounded-process-group-unavailable":
        stage = exc.details.get("nativeStage")
        number = exc.details.get("winError")
        known_stage = stage in (
            "CreateJobObjectW",
            "AssignProcessToJobObject",
            "SetInformationJobObject",
            "InitializeProcThreadAttributeList",
            "UpdateProcThreadAttribute",
        )
        if known_stage and type(number) is int and 0 <= number <= 0xFFFFFFFF:
            error.details.update(nativeStage=stage, winError=number)
            error.add_note(f"Windows process group: nativeStage={stage}, winError={number}")
    return error


def _git_paths(cwd: Path, argv: list[str]) -> list[str]:
    try:
        completed = run_bounded_command(
            argv,
            cwd=cwd,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=MAX_GIT_OUTPUT_BYTES,
            isolate_git_environment=True,
        )
    except LifecycleError as exc:
        raise _git_path_failure(exc) from exc
    except OSError as exc:
        raise LifecycleError("git-command-failed", "Git changed-file command could not start") from exc
    if completed.returncode:
        raise LifecycleError("git-command-failed", "Git changed-file command failed")
    paths = []
    for raw in completed.stdout.split(b"\0"):
        if not raw:
            continue
        try:
            paths.append(raw.decode("utf-8", errors="strict"))
        except UnicodeDecodeError as exc:
            raise LifecycleError("git-path-encoding", "Git returned a non-UTF-8 repository path") from exc
    return paths


__all__ = ["GitPathInventory", "changed_files", "changed_path_inventory", "resolve_revision"]
