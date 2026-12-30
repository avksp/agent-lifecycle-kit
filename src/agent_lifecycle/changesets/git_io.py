"""Bounded, interruptible byte transport for local Git and inspection commands.

This module owns pipe reads and its direct subprocess. Adapter lifecycle,
qualification and process-group attestation remain at their existing owners.
"""

from __future__ import annotations

import math
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import IO, TYPE_CHECKING, cast

from agent_lifecycle.contracts import LifecycleError

if TYPE_CHECKING:
    from agent_lifecycle.changesets.windows_job import WindowsJobProcess

_CHUNK_BYTES = 65536
_POLL_SECONDS = 0.02
_CLEANUP_SECONDS = 0.5


def _spawn(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    writable: bool,
    deadline: float,
    on_started: Callable[[], None] | None,
) -> subprocess.Popen[bytes] | WindowsJobProcess:
    if os.name == "nt":
        from agent_lifecycle.changesets.windows_job import WindowsJobProcess

        child = WindowsJobProcess()
        child.start(argv, cwd, env, writable, deadline, on_started)
        return child
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if writable else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        bufsize=0,
        start_new_session=os.name == "posix",
    )


class _PipeReader:
    def __init__(self, owner: BoundedProcess, stream: IO[bytes], limit: int) -> None:
        self.owner = owner
        self.stream = stream
        self.limit = limit
        self.chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=2)
        self.buffer = bytearray()
        self.eof = False
        self.thread = threading.Thread(target=self._pump, name="alk-bounded-pipe", daemon=True)

    def _pump(self) -> None:
        total = 0
        try:
            while not self.owner.stopping.is_set():
                data = os.read(self.stream.fileno(), min(_CHUNK_BYTES, self.limit - total + 1))
                total += len(data)
                if total > self.limit:
                    self.owner.fail("bounded-process-output-limit")
                    return
                while not self.owner.stopping.is_set():
                    try:
                        self.chunks.put(data or None, timeout=_POLL_SECONDS)
                        break
                    except queue.Full:
                        continue
                if not data:
                    return
        except OSError:
            if not self.owner.stopping.is_set():
                self.owner.fail("bounded-process-read-failed")

        finally:
            self.stream.close()

    def _fill(self) -> None:
        while not self.eof:
            self.owner.check()
            try:
                chunk = self.chunks.get(timeout=self.owner.remaining())
            except queue.Empty:
                continue
            if chunk is None:
                self.eof = True
            else:
                self.buffer.extend(chunk)
            return

    def readline(self, max_bytes: int) -> bytes:
        while True:
            self.owner.check()
            end = self.buffer.find(b"\n")
            size = end + 1 if end >= 0 else len(self.buffer)
            if size > max_bytes:
                raise LifecycleError("bounded-process-line-limit", "Process line exceeds its byte limit")
            if end >= 0 or self.eof:
                value = bytes(self.buffer[:size])
                del self.buffer[:size]
                return value
            self._fill()

    def read(self, size: int) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining:
            self.owner.check()
            if not self.buffer and not self.eof:
                self._fill()
            if not self.buffer:
                break
            value = bytes(self.buffer[:remaining])
            del self.buffer[: len(value)]
            chunks.append(value)
            remaining -= len(value)
        return b"".join(chunks)

    def read_all(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = self.read(_CHUNK_BYTES)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)


class BoundedProcess:
    """Keep one absolute deadline across a streaming request/response session."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        deadline: float,
        max_stdout_bytes: int,
        max_stderr_bytes: int = 65536,
        writable: bool = False,
        isolate_git_environment: bool = False,
        on_started: Callable[[], None] | None = None,
    ) -> None:
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= time.monotonic():
            raise LifecycleError("bounded-process-timeout", "Process deadline is invalid or expired")
        if not argv or any(not isinstance(value, str) or "\0" in value for value in argv):
            raise LifecycleError("bounded-process-argv-invalid", "A shell-free argument vector is required")
        if any(type(value) is not int or value < 1 for value in (max_stdout_bytes, max_stderr_bytes)):
            raise LifecycleError("bounded-process-limit-invalid", "Positive byte limits are required")
        self.deadline = deadline
        self.closed = False
        self.stopping = threading.Event()
        self.failure: str | None = None
        self.stderr = bytearray()
        self.max_stderr_bytes = max_stderr_bytes
        self.writes: queue.Queue[tuple[bytes | None, threading.Event]] = queue.Queue(maxsize=1)
        env = dict(os.environ)
        if Path(argv[0]).stem.lower() == "git":
            if isolate_git_environment:
                # The metadata probe must see on-disk Git selection independently.
                env = {name: value for name, value in env.items() if not name.upper().startswith("GIT_")}
                env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
            env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
        self.threads: list[threading.Thread] = []
        self.process = _spawn(argv, cwd, env, writable, deadline, on_started)
        try:
            # Windows records successful creation inside the native ownership boundary.
            if os.name != "nt" and on_started is not None:
                on_started()
            self._start_transport(max_stdout_bytes, writable=writable)
        except BaseException:
            self.close()
            raise

    def _start_transport(self, max_stdout_bytes: int, *, writable: bool) -> None:
        stdout, stderr, stdin = self.process.stdout, self.process.stderr, self.process.stdin
        if stdout is None or stderr is None or (writable and stdin is None):
            raise LifecycleError(
                "bounded-process-pipe-unavailable",
                "Bounded process started without a required pipe",
                {"nextAction": "Retry the bounded command through its public entry point."},
            )
        self.stdout = _PipeReader(self, stdout, max_stdout_bytes)
        self.threads.append(self.stdout.thread)
        self.stdout.thread.start()
        reader = threading.Thread(target=self._drain_stderr, args=(stderr,), name="alk-bounded-stderr", daemon=True)
        self.threads.append(reader)
        reader.start()
        if writable:
            writer = threading.Thread(target=self._write_requests, args=(stdin,), name="alk-bounded-input", daemon=True)
            self.threads.append(writer)
            writer.start()

    def fail(self, code: str) -> None:
        if self.failure is None:
            self.failure = code

    def check(self) -> None:
        if self.failure:
            raise LifecycleError(self.failure, "Bounded process transport failed")
        if time.monotonic() >= self.deadline:
            raise LifecycleError("bounded-process-timeout", "Process exceeded its deadline")

    def remaining(self) -> float:
        self.check()
        return min(_POLL_SECONDS, max(0.0001, self.deadline - time.monotonic()))

    def _drain_stderr(self, stream: IO[bytes]) -> None:
        try:
            while not self.stopping.is_set():
                data = os.read(stream.fileno(), min(_CHUNK_BYTES, self.max_stderr_bytes - len(self.stderr) + 1))
                if not data:
                    return
                if len(self.stderr) + len(data) > self.max_stderr_bytes:
                    self.fail("bounded-process-stderr-limit")
                    return
                self.stderr.extend(data)
        except OSError:
            if not self.stopping.is_set():
                self.fail("bounded-process-read-failed")

        finally:
            stream.close()

    def _write_requests(self, stream: IO[bytes]) -> None:
        with stream:
            self._write_loop(stream)

    def _write_loop(self, stream: IO[bytes]) -> None:
        while not self.stopping.is_set():
            try:
                data, done = self.writes.get(timeout=_POLL_SECONDS)
            except queue.Empty:
                continue
            try:
                if data is None:
                    stream.close()
                    return
                view = memoryview(data)
                while view:
                    written = stream.write(view.tobytes())
                    if not written:
                        raise BrokenPipeError
                    view = view[written:]
                stream.flush()
            except (OSError, ValueError):
                self.fail("bounded-process-write-failed")
                return
            finally:
                done.set()

    def write_request(self, data: bytes | None) -> None:
        """Deliver one small batch request, or close its input, under the same clock."""
        if self.process.stdin is None or (data is not None and len(data) > 1024):
            raise LifecycleError("bounded-process-request-invalid", "A bounded batch request is required")
        done = threading.Event()
        while True:
            self.check()
            try:
                self.writes.put((data, done), timeout=self.remaining())
                break
            except queue.Full:
                continue
        while not done.wait(self.remaining()):
            self.check()
        self.check()

    def wait(self) -> int:
        returncode = self.process.poll()
        while returncode is None:
            time.sleep(self.remaining())
            returncode = self.process.poll()
        for thread in self.threads[1:2]:
            while thread.is_alive():
                thread.join(self.remaining())
        self.check()
        return returncode

    def close(self) -> None:
        if self.closed:
            return
        first = not self.stopping.is_set()
        self.stopping.set()
        try:
            if first or os.name == "nt":
                self._stop_child()
        except BaseException as original:
            try:
                self._finish_pipes()
            except (LifecycleError, OSError, RuntimeError, ValueError) as secondary:
                original.add_note(f"Pipe cleanup failed: {type(secondary).__name__}")
            if isinstance(original, subprocess.TimeoutExpired):
                raise LifecycleError(
                    "bounded-process-cleanup-failed", "Process did not exit during cleanup"
                ) from original
            raise
        self._finish_pipes()
        self.closed = True

    def _stop_child(self) -> None:
        if os.name == "nt":
            cast("WindowsJobProcess", self.process).finish()
            return
        denied = False
        if os.name == "posix":
            with suppress(ProcessLookupError):
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except PermissionError:
                    if self.process.poll() is None:
                        self.process.kill()
                        denied = True
        elif self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=_CLEANUP_SECONDS)
        if denied:
            raise LifecycleError("bounded-process-cleanup-failed", "Child group signal was denied")

    def _finish_pipes(self) -> None:
        deadline = time.monotonic() + _CLEANUP_SECONDS
        streams = (self.process.stdout, self.process.stderr, self.process.stdin)
        errors: list[Exception] = []
        for thread in self.threads:
            if thread.ident is not None:
                try:
                    thread.join(max(0.0, deadline - time.monotonic()))
                except RuntimeError as exc:
                    errors.append(exc)
        # A surviving pump owns its descriptor until the blocking call returns.
        for index, stream in enumerate(streams):
            if index < len(self.threads) and self.threads[index].is_alive():
                errors.append(LifecycleError("bounded-process-cleanup-failed", "Process pipe did not finish"))
            elif stream is not None and not stream.closed:
                try:
                    stream.close()
                except (OSError, ValueError) as exc:
                    errors.append(exc)
        if errors:
            raise LifecycleError(
                "bounded-process-cleanup-failed", "Process pipes did not finish during cleanup"
            ) from errors[0]

    def __enter__(self) -> BoundedProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def run_bounded_command(
    argv: list[str],
    *,
    cwd: Path,
    timeout_seconds: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int = 65536,
    isolate_git_environment: bool = False,
    on_started: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Capture bounded output. The optional launch observer must not block."""
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise LifecycleError("bounded-process-timeout-invalid", "A finite positive timeout is required")
    with BoundedProcess(
        argv,
        cwd=cwd,
        deadline=time.monotonic() + timeout_seconds,
        max_stdout_bytes=max_stdout_bytes,
        max_stderr_bytes=max_stderr_bytes,
        isolate_git_environment=isolate_git_environment,
        on_started=on_started,
    ) as transport:
        stdout = transport.stdout.read_all()
        returncode = transport.wait()
        return subprocess.CompletedProcess(argv, returncode, stdout, bytes(transport.stderr))


__all__ = ["BoundedProcess", "run_bounded_command"]
