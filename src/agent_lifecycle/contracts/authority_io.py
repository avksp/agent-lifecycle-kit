"""Root-bound regular-file I/O with held directory and file identities."""

from __future__ import annotations

import errno
import os
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from functools import cache
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from agent_lifecycle.contracts.errors import LifecycleError

MAX_AUTHORITY_PATH_BYTES = 4096


def normalize_authority_path(name: str, *, label: str = "path") -> str:
    """Validate portable authority path spelling without changing I/O bytes."""

    try:
        return "/".join(_relative_parts(name))
    except LifecycleError as exc:
        raise LifecycleError(exc.code, f"{label}: {exc.message}") from None


def resolve_authority_anchor(base_file: Path, reference: str, *, root: Path | None = None) -> Path:
    """Resolve a relative layout anchor within caller authority, without following links."""

    base = base_file.absolute().parent
    if root is None:
        cwd = Path.cwd()
        root = cwd if base.is_relative_to(cwd) else base
    root = root.absolute()
    if not isinstance(reference, str) or not reference or "\\" in reference or ":" in reference:
        raise LifecycleError("invalid-workflow-state", "packageRoot must be a portable relative anchor")
    if reference != ".":
        parts = reference.split("/")
        first = 0
        while first < len(parts) and parts[first] == "..":
            first += 1
        if first < len(parts):
            _relative_parts("/".join(parts[first:]))
        if len(reference.encode("utf-8")) > MAX_AUTHORITY_PATH_BYTES:
            raise LifecycleError("invalid-workflow-state", "packageRoot exceeds its size limit")
    if not base.is_relative_to(root):
        raise LifecycleError("authority-path-outside-root", "packageRoot escapes the authorized root")
    resolved_parts = list(base.relative_to(root).parts)
    for part in reference.split("/"):
        if part == ".":
            continue
        if part == "..":
            if not resolved_parts:
                raise LifecycleError("authority-path-outside-root", "packageRoot escapes the authorized root")
            resolved_parts.pop()
        else:
            resolved_parts.append(part)
    return root.joinpath(*resolved_parts)


def authority_location(path: Path, *, root: Path | None = None, runtime_aliases: bool = True) -> tuple[Path, str]:
    """Bind a portable path. Read-only callers can supply a canonical explicit root."""
    candidate = path.absolute()
    if runtime_aliases:
        root, candidate = _runtime_authority_location(candidate, root)
    elif root is None:
        raise LifecycleError("authority-root-required", "Canonical authority reads require an explicit root")
    root = root.absolute()
    try:
        relative_name = candidate.relative_to(root).as_posix()
    except ValueError:
        raise LifecycleError("authority-path-outside-root", "authority path escapes the authorized root") from None
    _relative_parts(relative_name)
    return root, relative_name


def _runtime_authority_location(candidate: Path, root: Path | None) -> tuple[Path, Path]:
    if root is None:
        # Only runtime-owned anchors may resolve platform aliases such as macOS /var.
        anchors = (Path.cwd(), Path(tempfile.gettempdir()))
        for anchor in anchors:
            try:
                relative = candidate.relative_to(anchor)
            except ValueError:
                continue
            root = anchor.resolve(strict=True)
            candidate = root / relative
            break
        else:
            root = Path(candidate.anchor)
    root = root.absolute()
    runtime_temp = Path(tempfile.gettempdir())
    try:
        root_tail = root.relative_to(runtime_temp)
        candidate_tail = candidate.relative_to(runtime_temp)
    except ValueError:
        pass
    else:
        root = runtime_temp.resolve(strict=True) / root_tail
        candidate = runtime_temp.resolve(strict=True) / candidate_tail
    return root, candidate


def _relative_parts(name: str) -> tuple[str, ...]:
    if not isinstance(name, str) or not name or "\\" in name or ":" in name or "\x00" in name:
        raise LifecycleError("invalid-repo-path", "authority path must be portable and relative")
    try:
        if len(name.encode("utf-8")) > MAX_AUTHORITY_PATH_BYTES:
            raise ValueError
    except (UnicodeError, ValueError):
        raise LifecycleError("invalid-repo-path", "authority path exceeds its encoding or size limit") from None
    parts = tuple(name.split("/"))
    for part in parts:
        if part in {"", ".", ".."} or part.endswith((".", " ")):
            raise LifecycleError("invalid-repo-path", "authority path contains an alias or traversal")
        stem = part.split(".", 1)[0].upper()
        if stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} or (
            len(stem) == 4 and stem[:3] in {"COM", "LPT"} and stem[3] in "123456789\u00b9\u00b2\u00b3"
        ):
            raise LifecycleError("invalid-repo-path", "authority path contains a reserved device name")
    return parts


def _require_primitives() -> None:
    if os.name == "nt":
        return
    if not (
        getattr(os, "O_NOFOLLOW", 0)
        and getattr(os, "O_DIRECTORY", 0)
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
    ):
        raise LifecycleError("authority-io-unavailable", "safe authority I/O primitives are unavailable")


def _same_identity(before: os.stat_result, after: os.stat_result, *, content: bool = False) -> None:
    fields: tuple[str, ...] = ("st_dev", "st_ino", "st_mode")
    if content:
        fields += ("st_size", "st_mtime_ns")
        if os.name != "nt":
            fields += ("st_ctime_ns",)
    if any(getattr(before, field) != getattr(after, field) for field in fields):
        raise LifecycleError("authority-input-changed", "authority input changed during I/O")


def _require_regular(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise LifecycleError("authority-input-not-regular", "authority input must be a non-symlink regular file")


class _Directory:
    def __init__(self, path: Path, fd: int | None, handle: int | None = None, *, writable: bool = False) -> None:
        self.path = path
        self.fd = fd
        self.handle = handle
        self.writable = writable
        self.owner_thread = threading.current_thread()
        self.identity = path.lstat() if handle is not None else None

    def close(self) -> None:
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)
        if self.handle is not None:
            handle, self.handle = self.handle, None
            _windows_close(handle)

    def stat_child(self, name: str) -> os.stat_result:
        if self.fd is not None:
            return os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        return os.stat(os.path.join(self.path, name), follow_symlinks=False)  # noqa: PTH116, PTH118

    def open_child(self, name: str) -> int:
        if self.fd is not None:
            return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        return _windows_file(self.path / name)

    def write_child(self, name: str, *, append: bool, mode: int) -> int:
        if self.fd is not None:
            flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            flags |= os.O_APPEND if append else os.O_CREAT | os.O_EXCL
            return os.open(name, flags, mode, dir_fd=self.fd)
        return _windows_file(self.path / name, operation="append" if append else "create", private=mode == 0o600)

    def mkdir_child(self, name: str, mode: int) -> None:
        if self.fd is not None:
            os.mkdir(name, mode, dir_fd=self.fd)
        elif mode == 0o700:
            from .windows_security import create_private_directory

            create_private_directory(str(self.path / name))
        else:
            (self.path / name).mkdir(mode=mode)

    def unlink_child(self, name: str) -> None:
        if self.fd is not None:
            os.unlink(name, dir_fd=self.fd)
        else:
            (self.path / name).unlink()

    def replace_child(self, source: str, destination: str) -> None:
        if self.fd is not None:
            os.replace(source, destination, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        else:
            _windows_rename(self, source, destination, directory=False, replace=True)

    def sync(self) -> None:
        if self.fd is not None:
            os.fsync(self.fd)
        elif self.handle is not None:
            if not self.writable:
                raise LifecycleError("authority-io-unavailable", "Directory write authority is required")
            api = _windows_api()
            if not api.FlushFileBuffers(self.handle):
                raise LifecycleError("authority-durability-unavailable", "Directory durability barrier failed")
        else:
            raise LifecycleError("authority-io-unavailable", "Directory handle is unavailable")


def _held_windows_directory(
    path: Path, *, writable: bool, held_directories: dict[Path, _Directory] | None
) -> _Directory:
    held = (held_directories or {}).get(path)
    if held is None:
        handle = _windows_directory(path, writable=writable)
        try:
            return _Directory(path, None, handle, writable=writable)
        except BaseException:
            _windows_close(handle)
            raise
    if (
        held.path != path
        or held.owner_thread is not threading.current_thread()
        or held.handle is None
        or held.identity is None
        or (writable and not held.writable)
    ):
        raise LifecycleError("authority-io-unavailable", "Held directory capability is unavailable or insufficient")
    _same_identity(held.identity, path.lstat())
    from .windows_security import duplicate_directory_handle

    handle = duplicate_directory_handle(held.handle)
    try:
        return _Directory(path, None, handle, writable=writable)
    except BaseException:
        _windows_close(handle)
        raise


@contextmanager
def _parent(
    root: Path,
    relative_name: str,
    *,
    create: bool = False,
    private: bool = False,
    private_existing: bool = True,
    writable: bool = False,
    held_directories: dict[Path, _Directory] | None = None,
    expected_authority_identity: tuple[int, int] | None = None,
) -> Iterator[tuple[_Directory, str]]:
    _require_primitives()
    authority_depth = len(root.parts) - 1
    parts = (*root.parts[1:], *_relative_parts(relative_name))
    root = Path(root.anchor)
    with ExitStack() as stack:
        if os.name == "nt":
            current = _held_windows_directory(
                root, writable=writable and len(parts) == 1, held_directories=held_directories
            )
        else:
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            current = _Directory(root, fd)
        stack.callback(current.close)
        bindings: list[tuple[_Directory, str, os.stat_result]] = []
        security_bindings: list[tuple[int, str]] = []
        root_info = root.stat(follow_symlinks=False)
        _confirm_posix_root(current, root_info)
        _require_authority_root_identity(current, root_info, 0, authority_depth, expected_authority_identity)
        private_started = False
        for index, part in enumerate(parts[:-1]):
            made = False
            try:
                before = current.stat_child(part)
            except FileNotFoundError:
                if not create:
                    _report_missing_descendant(
                        root,
                        root_info,
                        bindings,
                        index,
                        authority_depth,
                        expected_authority_identity,
                    )
                    raise
                try:
                    current.mkdir_child(part, 0o700 if private else 0o755)
                    made = True
                except FileExistsError:
                    pass
                before = current.stat_child(part)
            if not stat.S_ISDIR(before.st_mode) or getattr(before, "st_file_attributes", 0) & 0x400:
                raise LifecycleError("authority-input-symlink", "authority directory must not be a link")
            if current.fd is None:
                child = _held_windows_directory(
                    current.path / part,
                    writable=writable and index == len(parts) - 2,
                    held_directories=held_directories,
                )
            else:
                fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current.fd)
                child = _Directory(current.path / part, fd)
            stack.callback(child.close)
            if child.fd is not None:
                _same_identity(before, os.fstat(child.fd))
            private_started |= index >= authority_depth - 1 and (
                part == ".alk" or made or (private_existing and index == len(parts) - 2)
            )
            before = _apply_authority_directory_privacy(child, before, private and private_started, security_bindings)
            _require_authority_root_identity(child, before, index + 1, authority_depth, expected_authority_identity)
            bindings.append((current, part, before))
            current = child
        _check_bindings(root, root_info, bindings)
        yield current, parts[-1]
        _check_bindings(root, root_info, bindings)
        if security_bindings:
            from .windows_security import private_handle_fingerprint

            for handle, fingerprint in security_bindings:
                if private_handle_fingerprint(handle) != fingerprint:
                    raise LifecycleError("authority-input-changed", "Private directory access policy changed")


def _apply_authority_directory_privacy(
    child: _Directory,
    before: os.stat_result,
    private: bool,
    security_bindings: list[tuple[int, str]],
) -> os.stat_result:
    if private and child.fd is not None:
        os.fchmod(child.fd, 0o700)
        before = os.fstat(child.fd)
    elif private and child.handle is not None:
        from .windows_security import private_handle_fingerprint

        security_bindings.append((child.handle, private_handle_fingerprint(child.handle)))
    return before


def _confirm_posix_root(directory: _Directory, info: os.stat_result) -> None:
    if directory.fd is not None:
        _same_identity(info, os.fstat(directory.fd))


class AuthorityDescendantMissing(FileNotFoundError):
    """A first observation found no descendant below the verified authority root."""


def _report_missing_descendant(
    root: Path,
    root_info: os.stat_result,
    bindings: list[tuple[_Directory, str, os.stat_result]],
    parent_depth: int,
    authority_depth: int,
    expected: tuple[int, int] | None,
) -> None:
    if expected is not None and parent_depth >= authority_depth:
        _check_bindings(root, root_info, bindings)
        raise AuthorityDescendantMissing(errno.ENOENT, "Authority descendant does not exist") from None


def _require_authority_root_identity(
    directory: _Directory,
    info: os.stat_result,
    depth: int,
    authority_depth: int,
    expected: tuple[int, int] | None,
) -> None:
    if expected is None or depth != authority_depth:
        return
    actual = os.fstat(directory.fd) if directory.fd is not None else directory.identity
    if actual is None or (actual.st_dev, actual.st_ino) != expected:
        raise LifecycleError("authority-input-changed", "Authority directory differs from the verified root")
    _same_identity(info, actual)


def _check_bindings(root: Path, info: os.stat_result, bindings: list[tuple[_Directory, str, os.stat_result]]) -> None:
    _same_identity(info, root.stat(follow_symlinks=False))
    for parent, name, before in bindings:
        _same_identity(before, parent.stat_child(name))


@contextmanager
def hold_authority_directory(
    path: Path,
    *,
    root: Path | None = None,
    runtime_aliases: bool = True,
    writable: bool = False,
    held_directories: dict[Path, _Directory] | None = None,
) -> Iterator[_Directory]:
    """Pin a directory and all ancestors, without inventing a leaf artifact."""
    root, name = authority_location(path / ".directory-check", root=root, runtime_aliases=runtime_aliases)
    with _parent(root, name, writable=writable, held_directories=held_directories) as (directory, _):
        yield directory


def sync_authority_directory(path: Path) -> None:
    """Require a real directory durability barrier on the selected platform."""
    with hold_authority_directory(path, writable=True) as directory:
        directory.sync()


@contextmanager
def hold_authority_parent(
    path: Path, *, root: Path, expected_authority_identity: tuple[int, int]
) -> Iterator[tuple[_Directory, str]]:
    """Inspect an entry under the same verified authority root."""

    anchor, name = authority_location(path, root=root)
    with _parent(anchor, name, expected_authority_identity=expected_authority_identity) as (parent, leaf):
        yield parent, leaf


@contextmanager
def open_authority_read(path: Path, *, root: Path | None = None, runtime_aliases: bool = True) -> Iterator[BinaryIO]:
    """Hold a guarded stream; trust results only after successful context exit."""

    root, name = authority_location(path, root=root, runtime_aliases=runtime_aliases)
    found = False
    try:
        with _parent(root, name) as (parent, leaf):
            before_path = parent.stat_child(leaf)
            found = True
            with _open_authority_leaf(parent, leaf, before_path) as handle:
                yield handle
    except FileNotFoundError:
        if found:
            raise LifecycleError("authority-input-changed", "authority input changed during I/O") from None
        raise FileNotFoundError(errno.ENOENT, "authority input is unavailable") from None
    except OSError:
        raise LifecycleError("authority-input-unavailable", "authority input cannot be safely read") from None


@contextmanager
def _open_authority_leaf(parent: _Directory, leaf: str, before_path: os.stat_result) -> Iterator[BinaryIO]:
    _require_regular(before_path)
    fd = parent.open_child(leaf)
    with os.fdopen(fd, "rb", buffering=0) as handle:
        before = os.fstat(handle.fileno())
        _require_regular(before)
        _same_identity(before_path, before, content=True)
        yield handle
        _same_identity(before, os.fstat(handle.fileno()), content=True)
        _same_identity(before, parent.stat_child(leaf), content=True)


@contextmanager
def hold_authority_read_fd(path: Path, *, root: Path | None = None) -> Iterator[int]:
    """Borrow a read-only FD; validate file and parents at both boundaries."""
    root, name = authority_location(path, root=root)
    target = root / name
    descriptor = None
    try:
        with open_authority_read(target, root=root) as handle:
            before = os.fstat(handle.fileno())
            parents = [(parent, parent.lstat()) for parent in target.parents]
            descriptor = os.dup(handle.fileno())
            os.set_inheritable(descriptor, False)
        yield descriptor
        with open_authority_read(target, root=root) as handle:
            _same_identity(before, os.fstat(descriptor), content=True)
            _same_identity(before, os.fstat(handle.fileno()), content=True)
            for parent, identity in parents:
                _same_identity(identity, parent.lstat())
    except FileNotFoundError:
        if descriptor is None:
            raise
        raise LifecycleError("authority-input-changed", "authority input changed during I/O") from None
    except OSError:
        raise LifecycleError("authority-input-unavailable", "authority input cannot be safely read") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def read_authority_bytes(path: Path, *, max_bytes: int, root: Path | None = None) -> bytes:
    """Read bounded stable bytes from the actual descriptor consumed by the caller."""

    _require_authority_read_cap(max_bytes)
    with open_authority_read(path, root=root) as handle:
        data = _read_authority_stream(handle, max_bytes)
    return _require_authority_read_size(data, max_bytes)


def read_held_authority_bytes(
    parent: _Directory, leaf: str, expected_entry: os.stat_result, *, max_bytes: int
) -> bytes:
    """Read bounded bytes from the leaf already observed beneath a held parent."""

    _require_authority_read_cap(max_bytes)
    with _open_authority_leaf(parent, leaf, expected_entry) as handle:
        data = _read_authority_stream(handle, max_bytes)
    return _require_authority_read_size(data, max_bytes)


def _require_authority_read_cap(max_bytes: int) -> None:
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise LifecycleError("invalid-authority-input-cap", "authority input cap must be positive")


def _read_authority_stream(handle: BinaryIO, max_bytes: int) -> bytes:
    observed = os.fstat(handle.fileno()).st_size
    if observed > max_bytes:
        raise LifecycleError(
            "authority-input-too-large",
            "authority input exceeds its byte limit",
            {"observedBytes": observed, "limitBytes": max_bytes},
        )
    return handle.read(max_bytes + 1)


def _require_authority_read_size(data: bytes, max_bytes: int) -> bytes:
    if len(data) > max_bytes:
        raise LifecycleError(
            "authority-input-too-large",
            "authority input exceeds its byte limit",
            {"observedBytes": len(data), "limitBytes": max_bytes},
        )
    return data


def ensure_authority_directory(path: Path, *, private: bool = False) -> Path:
    """Create a guarded directory chain; never follow a writable-path symlink."""

    root, name = authority_location(path / ".directory-check")
    try:
        with _parent(root, name, create=True, private=private):
            pass
    except OSError:
        raise LifecycleError(
            "authority-directory-unavailable", "authority directory cannot be safely created"
        ) from None
    return path


def _write_fd(fd: int, data: bytes, *, mode: int | None = None) -> None:
    with os.fdopen(fd, "wb") as handle:
        _require_regular(os.fstat(handle.fileno()))
        if mode is not None and os.name != "nt":
            os.fchmod(handle.fileno(), mode)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def create_authority_bytes(path: Path, data: bytes, *, root: Path | None = None, private: bool = False) -> bytes:
    """Create only, using the held parent rather than reopening a checked path."""

    root, name = authority_location(path, root=root)
    mode = 0o600 if private else 0o644
    try:
        with _parent(root, name, create=True, private=private, writable=True) as (parent, leaf):
            with suppress(FileNotFoundError):
                _require_regular(parent.stat_child(leaf))
            fd = parent.write_child(leaf, append=False, mode=mode)
            _write_fd(fd, data, mode=mode if private else None)
            parent.sync()
    except FileExistsError:
        raise FileExistsError(errno.EEXIST, "authority output already exists") from None
    except OSError:
        raise LifecycleError("authority-output-unavailable", "authority output cannot be safely created") from None
    return data


def create_authority_directory(path: Path, files: dict[str, bytes], *, root: Path) -> None:
    """Publish a private, complete directory without replacing an existing name."""
    root, name = authority_location(path, root=root)
    path = root / name
    if not files or any(_relative_parts(name) != (name,) for name in files):
        raise LifecycleError("authority-directory-members-invalid", "provide relative leaf file names")
    with hold_authority_directory(path.parent, root=root, writable=True) as parent:
        try:
            parent.stat_child(path.name)
        except FileNotFoundError:
            pass
        else:
            raise LifecycleError("authority-directory-exists", "authority directory already exists")
        rename = _directory_no_replace(parent)
        stage_name = f".alk-stage-{uuid.uuid4().hex}"
        parent.mkdir_child(stage_name, 0o700)
        published = False
        try:
            prepared = _prepare_directory(parent, stage_name, files, root)
            _same_identity(prepared, parent.stat_child(stage_name))
            rename(stage_name, path.name)
            published = True
            _same_identity(prepared, parent.stat_child(path.name))
            parent.sync()
        except FileExistsError:
            raise LifecycleError(
                "authority-directory-exists", "authority directory already exists", {"stagingName": stage_name}
            ) from None
        except (OSError, LifecycleError) as exc:
            code = exc.code if isinstance(exc, LifecycleError) else "authority-directory-publish-failed"
            message = exc.message if isinstance(exc, LifecycleError) else "authority directory publication failed"
            detail = {"destinationMayHaveBeenPublished": True} if published else {"stagingName": stage_name}
            raise LifecycleError(code, message, detail) from None


def _prepare_directory(parent: _Directory, stage_name: str, files: dict[str, bytes], root: Path) -> os.stat_result:
    expected = parent.stat_child(stage_name)
    stage = parent.path / stage_name
    with hold_authority_directory(stage, root=root, writable=True, held_directories={parent.path: parent}) as held:
        if held.fd is not None:
            opened = os.fstat(held.fd)
            if opened.st_uid != os.geteuid() or stat.S_IMODE(opened.st_mode) & 0o077:
                raise LifecycleError("authority-directory-not-private", "prepared directory must be owner-only")
        else:
            from .windows_security import private_handle_fingerprint

            if held.handle is None or held.identity is None:
                raise LifecycleError("authority-io-unavailable", "prepared directory identity is unavailable")
            private_handle_fingerprint(held.handle)
            opened = held.identity
        _same_identity(expected, opened)
        for name, data in files.items():
            _write_fd(held.write_child(name, append=False, mode=0o600), data, mode=0o600)
        with os.scandir(held.fd if held.fd is not None else stage) as entries:
            if {entry.name for entry in entries} != files.keys():
                raise LifecycleError("authority-input-changed", "prepared directory members changed")
        held.sync()
    return opened


def _directory_no_replace(parent: _Directory) -> Callable[[str, str], None]:
    if sys.platform == "win32":

        def rename_windows(source: str, destination: str) -> None:
            _windows_rename(parent, source, destination, directory=True, replace=False)

        return rename_windows
    if parent.fd is None or sys.platform not in {"darwin", "linux"}:
        raise LifecycleError("authority-directory-publish-unavailable", "atomic directory publication is unavailable")

    import ctypes

    symbol, flags = ("renameatx_np", 4) if sys.platform == "darwin" else ("renameat2", 1)
    rename = getattr(ctypes.CDLL(None, use_errno=True), symbol, None)
    if rename is None:
        raise LifecycleError("authority-directory-publish-unavailable", "no-replace directory primitive is unavailable")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    fd = parent.fd

    def rename_posix(source: str, destination: str) -> None:
        if rename(fd, os.fsencode(source), fd, os.fsencode(destination), flags) == 0:
            return
        error = ctypes.get_errno()
        if error in {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP}:
            raise LifecycleError(
                "authority-directory-publish-unavailable", "filesystem lacks atomic no-replace support"
            )
        raise OSError(error, "authority directory publication failed")

    return rename_posix


def replace_authority_bytes(path: Path, data: bytes, *, root: Path | None = None) -> bytes:
    """Atomically replace one private regular artifact beneath a held parent."""

    root, name = authority_location(path, root=root)
    temporary = f".authority-{uuid.uuid4().hex}.tmp"
    try:
        with _parent(root, name, create=True, private=True, writable=True) as (parent, leaf):
            with suppress(FileNotFoundError):
                _require_regular(parent.stat_child(leaf))
            created = False
            try:
                fd = parent.write_child(temporary, append=False, mode=0o600)
                created = True
                _write_fd(fd, data, mode=0o600)
                parent.replace_child(temporary, leaf)
                created = False
                parent.sync()
            finally:
                if created:
                    parent.unlink_child(temporary)
    except OSError:
        raise LifecycleError("authority-output-unavailable", "authority output cannot be safely replaced") from None
    return data


class AuthorityAppendInput(NamedTuple):
    """The journal stat from a guarded read, or its verified absence."""

    identity: os.stat_result | None


def _require_append_input(
    expected: AuthorityAppendInput | None,
    observed: os.stat_result | None,
) -> None:
    if expected is None:
        return
    before = expected.identity
    if before is None or observed is None:
        if before is not observed:
            raise LifecycleError("authority-input-changed", "Authority journal presence changed")
    else:
        _same_identity(before, observed, content=True)


def require_authority_append_input(path: Path, expected: AuthorityAppendInput, *, root: Path) -> None:
    """Verify the prepared journal before any controller output is persisted."""

    root, name = authority_location(path, root=root)
    try:
        root_info = root.stat(follow_symlinks=False)
        expected_root = (root_info.st_dev, root_info.st_ino)
        with hold_authority_parent(
            root / name,
            root=root,
            expected_authority_identity=expected_root,
        ) as (parent, leaf):
            observed = _append_input_identity(parent, leaf)
    except AuthorityDescendantMissing:
        observed = None
    except FileNotFoundError:
        raise LifecycleError(
            "authority-input-changed", "Authority journal directory changed during preflight"
        ) from None
    except OSError:
        raise LifecycleError("authority-input-unavailable", "Authority journal cannot be safely read") from None
    _require_append_input(expected, observed)


def _append_input_identity(parent: _Directory, leaf: str) -> os.stat_result | None:
    try:
        before = parent.stat_child(leaf)
    except FileNotFoundError:
        return None
    with _open_authority_leaf(parent, leaf, before) as handle:
        return os.fstat(handle.fileno())


def append_authority_bytes(
    path: Path,
    data: bytes,
    *,
    root: Path | None = None,
    expected: AuthorityAppendInput | None = None,
) -> None:
    """Append to a regular file without following a final or parent alias."""

    root, name = authority_location(path, root=root)
    try:
        create = expected is None or expected.identity is None
        with _parent(root, name, create=create, private=True, private_existing=False, writable=True) as (parent, leaf):
            try:
                before = parent.stat_child(leaf)
            except FileNotFoundError:
                _require_append_input(expected, None)
                try:
                    fd = parent.write_child(leaf, append=False, mode=0o600)
                except FileExistsError:
                    if expected is not None:
                        raise LifecycleError(
                            "authority-input-changed", "Authority journal appeared before append"
                        ) from None
                    raise
            else:
                _require_regular(before)
                _require_append_input(expected, before)
                fd = parent.write_child(leaf, append=True, mode=0o600)
                try:
                    _same_identity(before, os.fstat(fd), content=True)
                except BaseException:
                    os.close(fd)
                    raise
            _write_fd(fd, data, mode=0o600)
            parent.sync()
    except FileNotFoundError:
        if expected is not None:
            raise LifecycleError(
                "authority-input-changed", "Authority journal became unavailable before append"
            ) from None
        raise LifecycleError("authority-output-unavailable", "authority journal cannot be safely appended") from None
    except OSError:
        raise LifecycleError("authority-output-unavailable", "authority journal cannot be safely appended") from None


def _windows_api() -> Any:
    if sys.platform != "win32":
        raise LifecycleError("authority-io-unavailable", "Windows authority I/O is unavailable")
    return _windows_api_bindings()


@cache
def _windows_api_bindings() -> Any:
    """Publish only complete bindings; concurrent first calls may build equivalent copies.

    Cache DLL/function configuration only. Handles, I/O, identities and ctypes'
    thread-local last-error values remain live at each call site.
    """
    if sys.platform != "win32":
        raise LifecycleError("authority-io-unavailable", "Windows authority I/O is unavailable")
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    api.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    api.GetFileInformationByHandleEx.restype = wintypes.BOOL
    api.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    api.FlushFileBuffers.restype = wintypes.BOOL
    return api


def _windows_open(path: Path, *, directory: bool, operation: str = "read", private: bool = False) -> int:
    if sys.platform != "win32":
        raise LifecycleError("authority-io-unavailable", "Windows authority I/O is unavailable")
    import ctypes
    from ctypes import wintypes

    api = _windows_api()
    # Hold read access and exclude both rename and in-place reparse writers.
    access = {
        "read": 0x80000000,
        "create": 0x40000000,
        "append": 0x40000000,
        "rename": 0x00010000,
        "sync": 0xC0000000,
        "security": 0x00020000,
        "delete": 0x80010000,
    }[operation]

    def create(attributes: Any = None) -> Any:
        return api.CreateFileW(
            str(path),
            access,
            7 if operation == "security" else 1,
            attributes,
            1 if operation == "create" else 3,
            0x00200000 | (0x02000000 if directory else 0),
            None,
        )

    def open_with_sharing_retry(attributes: Any = None) -> tuple[Any, int]:
        deadline = time.perf_counter() + 0.1
        error = 0
        for attempt in range(21):
            if attempt and time.perf_counter() >= deadline:
                break
            handle = create(attributes)
            if handle != ctypes.c_void_p(-1).value:
                return handle, 0
            error = ctypes.get_last_error()
            remaining = deadline - time.perf_counter()
            if error != 32 or attempt == 20 or remaining <= 0:
                break
            time.sleep(min(0.005, remaining))
        return handle, error

    if private and operation == "create":
        from .windows_security import private_creation_attributes

        with private_creation_attributes(directory=False) as attributes:
            handle, error = open_with_sharing_retry(attributes)
    else:
        handle, error = open_with_sharing_retry()
    if handle == ctypes.c_void_p(-1).value:
        if error in {2, 3}:
            raise FileNotFoundError(errno.ENOENT, "authority input is unavailable")
        if error in {80, 183}:
            raise FileExistsError(errno.EEXIST, "authority output already exists")
        raise LifecycleError(
            "authority-input-unavailable",
            "authority input cannot be safely opened",
            {"winerror": error, "operation": operation},
        )
    attributes = (wintypes.DWORD * 2)()
    try:
        if not api.GetFileInformationByHandleEx(handle, 9, ctypes.byref(attributes), ctypes.sizeof(attributes)):
            raise LifecycleError("authority-io-unavailable", "authority handle attributes are unavailable")
        if attributes[0] & 0x400 or bool(attributes[0] & 0x10) != directory:
            raise LifecycleError("authority-input-symlink", "authority input has an unsafe file type")
    except BaseException:
        api.CloseHandle(handle)
        raise
    return handle


def _windows_directory(path: Path, *, writable: bool = False) -> int:
    return _windows_open(path, directory=True, operation="sync" if writable else "read")


def _windows_link(parent: _Directory, source_fd: int, destination: str) -> None:
    """Create a non-replacing hard link through the held source and parent."""
    if sys.platform != "win32":
        raise LifecycleError("authority-io-unavailable", "Windows authority I/O is unavailable")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    if parent.handle is None or not parent.writable:
        raise LifecycleError("authority-io-unavailable", "Held writable directory is required")
    name = destination.encode("utf-16-le")

    class LinkInfo(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * (len(name) // 2 + 1)),
        ]

    class IoStatus(ctypes.Structure):
        _fields_ = [("StatusOrPointer", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    # FILE_LINK_INFORMATION requires NULL for a link in the source's own
    # directory. Its simple name is resolved relative to that held source;
    # the separately held parent continues to deny write/rename reopening.
    info = LinkInfo(0, None, len(name))
    ctypes.memmove(ctypes.addressof(info) + LinkInfo.FileName.offset, name, len(name))
    api = ctypes.WinDLL("ntdll")
    api.NtSetInformationFile.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(IoStatus),
        wintypes.LPVOID,
        wintypes.ULONG,
        ctypes.c_int,
    ]
    api.NtSetInformationFile.restype = wintypes.LONG
    io_status = IoStatus()
    status = api.NtSetInformationFile(
        msvcrt.get_osfhandle(source_fd), ctypes.byref(io_status), ctypes.byref(info), ctypes.sizeof(info), 11
    )
    if status != 0:
        raise OSError(status & 0xFFFFFFFF, "Private staging failed; original retained")


def _windows_rename(
    parent: _Directory,
    source: str,
    destination: str,
    *,
    directory: bool,
    replace: bool,
) -> None:
    """Rename within the source handle's directory while its parent stays guarded."""
    if sys.platform != "win32":
        raise LifecycleError("authority-io-unavailable", "Windows authority I/O is unavailable")
    import ctypes
    from ctypes import wintypes

    if parent.handle is None:
        raise LifecycleError("authority-io-unavailable", "Windows directory handle is unavailable")
    name = destination.encode("utf-16-le")

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * (len(name) // 2 + 1)),
        ]

    class IoStatus(ctypes.Structure):
        _fields_ = [("StatusOrPointer", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    # Native simple-name rename avoids Win32 path expansion and target-directory reopen.
    info = RenameInfo(int(replace), None, len(name))
    ctypes.memmove(ctypes.addressof(info) + RenameInfo.FileName.offset, name, len(name))
    api = ctypes.WinDLL("ntdll")
    api.NtSetInformationFile.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(IoStatus),
        wintypes.LPVOID,
        wintypes.ULONG,
        ctypes.c_int,
    ]
    api.NtSetInformationFile.restype = wintypes.LONG
    io_status = IoStatus()
    handle = _windows_open(parent.path / source, directory=directory, operation="rename")
    try:
        status = api.NtSetInformationFile(handle, ctypes.byref(io_status), ctypes.byref(info), ctypes.sizeof(info), 10)
        if status != 0:
            native_status = status & 0xFFFFFFFF
            if not replace:
                if native_status == 0xC0000035:  # STATUS_OBJECT_NAME_COLLISION
                    raise FileExistsError(errno.EEXIST, "authority directory already exists")
                raise LifecycleError(
                    "authority-directory-publish-failed",
                    "authority directory publication failed",
                    {"ntStatus": native_status},
                )
            raise LifecycleError(
                "authority-output-unavailable",
                "authority output cannot be safely replaced",
                {"ntStatus": native_status},
            )
    finally:
        _windows_close(handle)


def _windows_file(path: Path, *, operation: str = "read", private: bool = False) -> int:
    if sys.platform != "win32":
        raise LifecycleError("authority-io-unavailable", "Windows authority I/O is unavailable")
    import msvcrt

    handle = _windows_open(path, directory=False, operation=operation, private=private)
    try:
        flags = os.O_RDONLY if operation == "read" else os.O_WRONLY
        if operation == "append":
            flags |= os.O_APPEND
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
    except BaseException:
        _windows_close(handle)
        raise


def _windows_close(handle: int) -> None:
    _windows_api().CloseHandle(handle)
