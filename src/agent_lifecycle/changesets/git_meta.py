"""Capture repository-local Git metadata pins for a task attempt."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Protocol

from agent_lifecycle.changesets.git_io import run_bounded_command
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.authority_io import hold_authority_directory, open_authority_read

MAX_GIT_META_FILE_BYTES = 4 * 1024 * 1024
MAX_GIT_DIRECTORY_REFERENCE_BYTES = 64 * 1024
_UNAVAILABLE = "git-meta-pins-unavailable"

# Repository-local files that shape what Git reports. A pin is the SHA-256 of
# the file bytes or ``None`` when the file is absent.
GIT_META_PIN_PATHS: tuple[str, ...] = (".git/info/exclude", ".gitattributes", ".git/config")


class _HeldDirectory(Protocol):
    @property
    def path(self) -> Path: ...

    def stat_child(self, name: str) -> os.stat_result: ...


def capture_git_meta_pins(repository_root: Path) -> dict[str, str | None]:
    """Capture pins only after Git agrees with the guarded common-directory resolver."""
    try:
        with ExitStack() as stack:
            root = stack.enter_context(hold_authority_directory(repository_root, root=repository_root))
            git_dir, common_dir = stack.enter_context(_hold_git_directories(root))
            _require_git_directories(stack, root.path, git_dir, common_dir)
            pins: dict[str, str | None] = {}
            for relative in GIT_META_PIN_PATHS:
                anchor = common_dir.path if relative.startswith(".git/") else root.path
                data = _read_bounded(stack, anchor, relative.removeprefix(".git/"), MAX_GIT_META_FILE_BYTES)
                pins[relative] = hashlib.sha256(data).hexdigest() if data is not None else None
            return pins
    except LifecycleError as exc:
        if exc.code == _UNAVAILABLE:
            raise
        raise LifecycleError(_UNAVAILABLE, "the project Git metadata could not be safely read") from exc
    except (OSError, UnicodeError) as exc:
        raise LifecycleError(_UNAVAILABLE, "the project Git metadata could not be safely read") from exc


@contextmanager
def _hold_git_directories(root: _HeldDirectory) -> Iterator[tuple[_HeldDirectory, _HeldDirectory]]:
    with ExitStack() as stack:
        marker = root.stat_child(".git")
        mode = marker.st_mode
        if S_ISDIR(mode):
            path = root.path / ".git"
        elif S_ISREG(mode):
            reference = _read_bounded(stack, root.path, ".git", MAX_GIT_DIRECTORY_REFERENCE_BYTES, expected=marker)
            if reference is None or not reference.startswith(b"gitdir: "):
                raise LifecycleError(_UNAVAILABLE, "the Git directory reference is malformed")
            path = _reference_path(root.path, reference[len(b"gitdir: ") :])
        else:
            raise LifecycleError(_UNAVAILABLE, "the project Git directory marker has an invalid type")

        git_dir = stack.enter_context(hold_authority_directory(path, root=path))
        if S_ISDIR(mode) and not _same_identity(marker, git_dir.stat_child(".")):
            raise LifecycleError(_UNAVAILABLE, "the Git directory marker changed during pinning")
        reference = _read_directory_reference(stack, git_dir, "commondir")
        common_dir: _HeldDirectory = git_dir
        if reference is not None:
            common_path = _reference_path(git_dir.path, reference)
            if S_ISDIR(mode) and str(common_path) != str(git_dir.path):
                raise LifecycleError(_UNAVAILABLE, "a project Git directory redirects its common directory")
            common_dir = _hold_observed_directory(stack, git_dir, common_path)
        linked = common_dir is not git_dir and not _same_identity(git_dir.stat_child("."), common_dir.stat_child("."))
        if linked:
            _require_worktree_registration(stack, root, marker, git_dir, common_dir)

        yield git_dir, common_dir

        absent = []
        if reference is None:
            absent.append("commondir")
        if S_ISREG(mode) and not linked:
            # An admin directory with a backreference must still name its common directory.
            absent.append("gitdir")
        for name in absent:
            with suppress(FileNotFoundError):
                git_dir.stat_child(name)
                raise LifecycleError(_UNAVAILABLE, "the Git directory registration is incomplete or changed")


def _require_worktree_registration(
    stack: ExitStack,
    root: _HeldDirectory,
    marker: os.stat_result,
    git_dir: _HeldDirectory,
    common_dir: _HeldDirectory,
) -> None:
    registry = stack.enter_context(
        hold_authority_directory(
            common_dir.path / "worktrees",
            root=common_dir.path,
            runtime_aliases=False,
        )
    )
    entry = registry.path / git_dir.path.name
    registered = stack.enter_context(hold_authority_directory(entry, root=registry.path, runtime_aliases=False))
    if (
        not _same_identity(common_dir.stat_child("worktrees"), registry.stat_child("."))
        or not _same_identity(registry.stat_child(entry.name), registered.stat_child("."))
        or not _same_identity(registered.stat_child("."), git_dir.stat_child("."))
    ):
        raise LifecycleError(_UNAVAILABLE, "the Git directory is outside the common worktree registry")

    reference = _read_directory_reference(stack, registered, "gitdir")
    if reference is None:
        raise LifecycleError(_UNAVAILABLE, "the linked Git directory is missing its checkout reference")
    checkout_marker = _reference_path(registered.path, reference, leaf=".git")
    checkout = _hold_observed_directory(stack, root, checkout_marker.parent)
    # Compare the parent as well as the marker so a hard link in another
    # checkout cannot make its marker the registered one.
    if not _same_identity(root.stat_child("."), checkout.stat_child(".")) or not _same_identity(
        marker, checkout.stat_child(checkout_marker.name)
    ):
        raise LifecycleError(_UNAVAILABLE, "the linked Git directory is registered to a different checkout")


def _hold_observed_directory(stack: ExitStack, expected: _HeldDirectory, observed: Path) -> _HeldDirectory:
    # Aliases must pass the no-follow authority checks too.
    if str(observed) == str(expected.path):
        return expected
    return stack.enter_context(hold_authority_directory(observed, root=observed))


def _same_identity(expected: os.stat_result, observed: os.stat_result) -> bool:
    return bool(expected.st_ino) and expected.st_mode == observed.st_mode and os.path.samestat(expected, observed)


def _read_directory_reference(stack: ExitStack, directory: _HeldDirectory, name: str) -> bytes | None:
    expected = None
    with suppress(FileNotFoundError):
        expected = directory.stat_child(name)
    data = _read_bounded(stack, directory.path, name, MAX_GIT_DIRECTORY_REFERENCE_BYTES, expected=expected)
    if (data is None) != (expected is None):
        raise LifecycleError(_UNAVAILABLE, "a Git directory reference changed during pinning")
    return data


def _reference_path(base: Path, data: bytes, *, leaf: str | None = None) -> Path:
    text = os.fsdecode(data.rstrip(b"\r\n"))
    if not text or any(character in text for character in "\r\n\0"):
        raise LifecycleError(_UNAVAILABLE, "a Git directory reference is malformed")
    if leaf is not None and Path(os.path.basename(text)) != Path(leaf):  # noqa: PTH119 - check the unnormalized leaf
        raise LifecycleError(_UNAVAILABLE, "the linked Git directory has an invalid checkout reference")
    path = Path(text)
    # Git uses leading parent steps for linked-worktree references. Refuse
    # interior traversal, which could hide unchecked directory components.
    parts = iter(path.parts)
    if not path.anchor:
        for part in parts:
            if part != "..":
                break
    if ".." in parts or (path.anchor and not path.is_absolute()):
        raise LifecycleError(_UNAVAILABLE, "a Git directory reference has ambiguous traversal")
    return Path(os.path.abspath(base / path))  # noqa: PTH100 - keep directory binding free of symlink resolution


def _require_git_directories(stack: ExitStack, root: Path, git_dir: _HeldDirectory, common_dir: _HeldDirectory) -> None:
    # An explicit gitdir rejects invalid references even inside a parent repository.
    completed = run_bounded_command(
        ["git", "--git-dir", ".git", "rev-parse", "--path-format=absolute", "--absolute-git-dir", "--git-common-dir"],
        cwd=root,
        timeout_seconds=10.0,
        max_stdout_bytes=MAX_GIT_DIRECTORY_REFERENCE_BYTES,
        isolate_git_environment=True,
    )
    if completed.returncode != 0:
        raise LifecycleError(_UNAVAILABLE, "the project Git directory reference is invalid")
    paths = completed.stdout.removesuffix(b"\n").split(b"\n")
    if len(paths) != 2:
        raise LifecycleError(_UNAVAILABLE, "Git did not report both directories")
    for expected, reported in zip((git_dir, common_dir), paths, strict=True):
        observed = _hold_observed_directory(stack, expected, _reference_path(root, reported))
        if not _same_identity(expected.stat_child("."), observed.stat_child(".")):
            raise LifecycleError(_UNAVAILABLE, "Git directory observations disagree with held directories")


def _read_bounded(
    stack: ExitStack, anchor: Path, relative: str, max_bytes: int, *, expected: os.stat_result | None = None
) -> bytes | None:
    try:
        handle = stack.enter_context(open_authority_read(anchor / relative, root=anchor, runtime_aliases=False))
    except FileNotFoundError:
        return None
    info = os.fstat(handle.fileno())
    if expected is not None and not _same_identity(expected, info):
        raise LifecycleError(_UNAVAILABLE, f"{relative} changed during pinning")
    size = info.st_size
    if size > max_bytes:
        raise LifecycleError(_UNAVAILABLE, f"{relative} exceeds the pin byte limit")

    # The authority stream is unbuffered and may return short reads.
    data = bytearray()
    while len(data) <= max_bytes:
        chunk = handle.read(min(64 * 1024, max_bytes + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    if len(data) > max_bytes:
        raise LifecycleError(_UNAVAILABLE, f"{relative} exceeds the pin byte limit")
    if len(data) != size:
        raise LifecycleError(_UNAVAILABLE, f"{relative} changed size during pinning")
    return bytes(data)
