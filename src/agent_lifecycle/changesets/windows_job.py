"""Windows-only launcher for BoundedProcess. Pipe transport stays in git_io."""

from __future__ import annotations

import ctypes
import math
import msvcrt
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO

import agent_lifecycle.changesets.windows_job_api as api
from agent_lifecycle.contracts import LifecycleError

_START_LOCK = threading.Lock()
_HANDLE_LIST = 0x20002
_JOB_LIST = 0x2000D
_STARTF_USESTDHANDLES = 0x100
_EXTENDED_STARTUPINFO_PRESENT = 0x80000
_CREATE_UNICODE_ENVIRONMENT = 0x400
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_WAIT_TIMEOUT = 258


def _native_error() -> int:
    return int(vars(ctypes)["get_last_error"]())


def _require(value: object, stage: str) -> None:
    if not value:
        raise LifecycleError(
            "bounded-process-group-unavailable",
            "Windows child setup failed",
            {"nativeStage": stage, "winError": _native_error()},
        )


def _close(handle: int) -> None:
    if not api.close_handle(handle):
        raise LifecycleError("bounded-process-cleanup-failed", "Windows handle close failed")


def _environment(env: dict[str, str]) -> str:
    seen: set[str] = set()
    for key, value in env.items():
        if not key or "=" in key[1:] or "\0" in key or "\0" in value or key.upper() in seen:
            raise ValueError("Invalid Windows environment")
        seen.add(key.upper())
    return "".join(f"{key}={env[key]}\0" for key in sorted(env, key=str.upper)) + "\0"


def _application(name: str, env: dict[str, str]) -> str:
    """Use the caller's explicit path or absolute PATH entries, never implicit cwd search."""
    path = Path(name)
    if path.is_absolute():
        return str(path)
    if not name or name != path.name or ":" in name:
        raise FileNotFoundError("Executable must be absolute or a bare name")
    filename = name if path.suffix else name + ".exe"
    search = next((v for k, v in env.items() if k.upper() == "PATH"), "")
    for entry in search.split(os.pathsep):
        directory = Path(entry.strip('"'))
        if directory.is_absolute() and (candidate := directory / filename).is_file():
            return str(candidate)
    raise FileNotFoundError("Executable unavailable on absolute PATH")


def _pipe(owned: ExitStack, temporary: ExitStack, *, write: bool = False) -> tuple[IO[bytes], int]:
    read_fd, write_fd = os.pipe()
    parent, child = (write_fd, read_fd) if write else (read_fd, write_fd)
    temporary.callback(os.close, child)
    try:
        stream = os.fdopen(parent, "wb" if write else "rb", buffering=0)
    except BaseException:
        os.close(parent)
        raise
    owned.callback(stream.close)
    return stream, child


@contextmanager
def _attributes(group: int, handles: tuple[int, int, int]) -> Iterator[api.StartupInfoEx]:
    std = (ctypes.c_void_p * 3)(*handles)
    jobs = (ctypes.c_void_p * 1)(group)
    size = ctypes.c_size_t()
    api.initialize_attributes(None, 2, 0, ctypes.byref(size))
    _require(size.value, "InitializeProcThreadAttributeList")
    block = ctypes.create_string_buffer(size.value)
    _require(api.initialize_attributes(block, 2, 0, ctypes.byref(size)), "InitializeProcThreadAttributeList")
    try:
        for key, data in ((_HANDLE_LIST, std), (_JOB_LIST, jobs)):
            _require(
                api.update_attribute(block, 0, key, data, ctypes.sizeof(data), None, None), "UpdateProcThreadAttribute"
            )
        yield api.StartupInfoEx(
            cb=ctypes.sizeof(api.StartupInfoEx),
            flags=_STARTF_USESTDHANDLES,
            stdin=std[0],
            stdout=std[1],
            stderr=std[2],
            attrs=ctypes.addressof(block),
        )
    finally:
        api.delete_attributes(block)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LifecycleError("bounded-process-timeout", "Process deadline expired before launch")
    return min(remaining, threading.TIMEOUT_MAX)


class WindowsJobProcess:
    """Own one Job and process. BoundedProcess takes ownership of the parent pipes."""

    def __init__(self) -> None:
        self._info = api.ProcessInfo()
        self._job = 0
        self.returncode: int | None = None
        self.stdin: IO[bytes] | None = None
        self.stdout: IO[bytes]
        self.stderr: IO[bytes]

    @property
    def pid(self) -> int:
        return int(self._info.pid)

    def start(
        self,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        writable: bool,
        deadline: float,
        on_started: Callable[[], None] | None,
    ) -> None:
        if self._info.pid:
            raise RuntimeError("Process already started")
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        directory = os.fspath(cwd)
        if "\0" in directory or any("\0" in arg for arg in argv):
            raise ValueError("Invalid Windows command")
        environment = ctypes.create_unicode_buffer(_environment(env))
        executable = _application(argv[0], env)
        # Preserve the Windows subprocess audit boundary before acquiring
        # the launch lock or creating any inheritable descriptors.
        sys.audit("subprocess.Popen", executable, command.value, directory, env)
        with ExitStack() as owned:
            owned.callback(self.finish)
            try:
                with ExitStack() as temporary:
                    if not _START_LOCK.acquire(timeout=_remaining(deadline)):
                        raise LifecycleError("bounded-process-timeout", "Windows process launch lock timed out")
                    temporary.callback(_START_LOCK.release)
                    self._job = api.create_job(None, None)
                    _require(self._job, "CreateJobObjectW")
                    limits = api.ExtendedLimit(flags=_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
                    _require(
                        api.set_job_info(
                            self._job,
                            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                            ctypes.byref(limits),
                            ctypes.sizeof(limits),
                        ),
                        "SetInformationJobObject",
                    )
                    self.stdout, out = _pipe(owned, temporary)
                    self.stderr, err = _pipe(owned, temporary)
                    if writable:
                        self.stdin, source = _pipe(owned, temporary, write=True)
                    else:
                        source = os.open(os.devnull, os.O_RDONLY)
                        temporary.callback(os.close, source)
                    handle = vars(msvcrt)["get_osfhandle"]
                    handles = (handle(source), handle(out), handle(err))
                    with _attributes(self._job, handles) as startup:
                        for fd in (source, out, err):
                            os.set_inheritable(fd, True)
                        _remaining(deadline)
                        if not api.create_process(
                            executable,
                            command,
                            None,
                            None,
                            True,
                            _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT,
                            environment,
                            directory,
                            ctypes.byref(startup),
                            ctypes.byref(self._info),
                        ):
                            raise vars(ctypes)["WinError"](_native_error())
            finally:
                if self._info.process and on_started is not None:
                    on_started()
            owned.pop_all()

    def _wait(self, milliseconds: int) -> int | None:
        if self.returncode is not None:
            return self.returncode
        result = api.wait_for_single_object(self._info.process, milliseconds)
        if result == _WAIT_TIMEOUT:
            return None
        value = ctypes.c_ulong()
        if result != 0 or not api.get_exit_code(self._info.process, ctypes.byref(value)):
            raise LifecycleError("bounded-process-cleanup-failed", "Windows process status unavailable")
        self.returncode = int(value.value)
        return self.returncode

    def poll(self) -> int | None:
        return self._wait(0)

    def wait(self, timeout: float) -> int:
        result = self._wait(min(0xFFFFFFFE, max(0, math.ceil(timeout * 1000))))
        if result is None:
            raise subprocess.TimeoutExpired("bounded process", timeout)
        return result

    def kill(self) -> None:
        if self._job and not api.terminate_job(self._job, 1):
            raise LifecycleError("bounded-process-cleanup-failed", "Windows process group termination failed")

    @property
    def has_handles(self) -> bool:
        return bool(self._job or self._info.process or self._info.thread)

    def finish(self) -> None:
        """Make one bounded recovery pass, also when no caller receives the owner."""
        try:
            self.close_handles()
        except (LifecycleError, subprocess.TimeoutExpired) as original:
            if self.has_handles:
                try:
                    self.close_handles()
                except (LifecycleError, subprocess.TimeoutExpired):
                    original.add_note("Windows process cleanup retry failed")
            raise

    def close_handles(self) -> None:
        # Keep ownership until the corresponding close succeeds. A failed
        # Job close must not leave descendants running or hide the first error.
        errors: list[Exception] = []
        for release in (self._release_job, self._release_process, self._release_thread):
            try:
                release()
            except (LifecycleError, subprocess.TimeoutExpired) as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    def _release_job(self) -> None:
        if not self._job:
            return
        try:
            _close(self._job)
        except LifecycleError as original:
            try:
                self.kill()
            except LifecycleError:
                original.add_note("Emergency group termination failed")
            try:
                _close(self._job)
            except LifecycleError:
                original.add_note("Group handle is still owned after retry")
            else:
                self._job = 0
            raise
        self._job = 0

    def _release_thread(self) -> None:
        if self._info.thread:
            _close(self._info.thread)
            self._info.thread = None

    def _release_process(self) -> None:
        if self._info.process:
            try:
                self.wait(timeout=0.5)
            finally:
                _close(self._info.process)
                self._info.process = None
