"""Windows process creation tests use only disposable local child processes."""

from __future__ import annotations

import contextlib
import ctypes
import gc
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from agent_lifecycle.contracts import LifecycleError


@unittest.skipUnless(os.name == "nt", "Windows process creation ABI")
class WindowsJobTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Initialize Windows pipe and process support before any handle baseline.
        subprocess.run([sys.executable, "-I", "-S", "-c", "pass"], capture_output=True, check=True, timeout=8)

    def test_job_and_process_structures_match_windows_abi(self) -> None:
        from agent_lifecycle.changesets import windows_job_api as api

        wide = ctypes.sizeof(ctypes.c_void_p) == 8
        self.assertEqual(ctypes.sizeof(api.ProcessInfo), 24 if wide else 16)
        self.assertEqual(ctypes.sizeof(api.StartupInfoEx), 112 if wide else 72)
        self.assertEqual(api.StartupInfoEx.attrs.offset, 104 if wide else 68)
        self.assertEqual(api.StartupInfoEx.stdin.offset, 80 if wide else 56)
        self.assertEqual(ctypes.sizeof(api.ExtendedLimit), 144 if wide else 112)
        self.assertEqual(api.ExtendedLimit.flags.offset, 16)

    def setUp(self):
        from agent_lifecycle.changesets import windows_job

        self.mod = windows_job
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def launch(self, script, callback=None, *, writable=False, deadline=None):
        process = self.mod.WindowsJobProcess()
        process.start(
            [sys.executable, "-I", "-S", "-c", script],
            self.root,
            dict(os.environ, ALK_PROBE="Ж中"),
            writable,
            deadline or time.monotonic() + 8,
            callback,
        )
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                self.addCleanup(stream.close)
        self.addCleanup(process.close_handles)
        return process

    def test_interactive_pipes_and_callback(self):
        calls = []
        p = self.launch(
            "import sys,os;assert os.getenv('ALK_PROBE')=='Ж中';print(sys.stdin.readline().strip());print('other',file=sys.stderr);sys.exit(17)",
            lambda: calls.append(1),
            writable=True,
        )
        p.stdin.write(b"ok\n")
        self.assertEqual(p.wait(5), 17)
        self.assertEqual(p.stdout.read().strip(), b"ok")
        self.assertEqual(p.stderr.read().strip(), b"other")
        self.assertEqual(calls, [1])
        p.close_handles()
        self.assertEqual(p.poll(), 17)

    def test_audit_refusal_precedes_native_launch(self):
        callback = Mock()

        def audit(event, *args):
            if event == "subprocess.Popen":
                self.assertEqual(Path(args[0]), Path(sys.executable))
                self.assertEqual(args[1], subprocess.list2cmdline([sys.executable, "-I", "-S", "-c", "pass"]))
                self.assertEqual(Path(args[2]), self.root)
                self.assertEqual(args[3]["ALK_PROBE"], "Ж中")
                raise PermissionError("fixture")

        with (
            patch.object(self.mod.sys, "audit", side_effect=audit),
            patch.object(self.mod.api, "create_process") as create,
            self.assertRaises(PermissionError),
        ):
            self.launch("pass", callback)
        create.assert_not_called()
        callback.assert_not_called()

    def test_lock_timeout_never_starts_child(self):
        callback = Mock()
        with self.mod._START_LOCK, self.assertRaises(LifecycleError) as caught:
            self.launch("pass", callback, deadline=time.monotonic() + 0.04)
        self.assertEqual(caught.exception.code, "bounded-process-timeout")
        callback.assert_not_called()

    def test_callback_failure_reaps_before_return(self):
        callback = Mock(side_effect=RuntimeError("fixture"))
        proc = self.mod.WindowsJobProcess()
        with self.assertRaisesRegex(RuntimeError, "fixture"):
            proc.start(
                [sys.executable, "-I", "-c", "import time;time.sleep(12)"],
                self.root,
                dict(os.environ),
                True,
                time.monotonic() + 5,
                callback,
            )
        callback.assert_called_once_with()
        self.assertIsNotNone(proc.poll())
        self.assertTrue(all(s.closed for s in (proc.stdin, proc.stdout, proc.stderr)))

    def test_prelaunch_failures_cannot_invoke_callback_or_execute(self):
        for name in ("create_job", "set_job_info", "update_attribute", "create_process"):
            callback = Mock()
            with (
                self.subTest(name=name),
                patch.object(self.mod.api, name, return_value=0) as fail,
                self.assertRaises((LifecycleError, OSError)),
            ):
                self.launch("open('ran','w').close()", callback)
            callback.assert_not_called()
            fail.assert_called_once()
            self.assertFalse((self.root / "ran").exists())

    def test_cleanup_exception_after_creation_still_records_launch_once(self):
        original = self.mod.api.delete_attributes
        callback = Mock()

        def fail(block):
            original(block)
            raise RuntimeError("post-create")

        with (
            patch.object(self.mod.api, "delete_attributes", side_effect=fail),
            self.assertRaisesRegex(RuntimeError, "post-create"),
        ):
            self.launch("import time;time.sleep(12)", callback)
        callback.assert_called_once_with()

    def test_unrelated_handle_excluded_and_child_in_exact_job(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateEventW.restype = ctypes.c_void_p
        raw = kernel.CreateEventW(None, 1, 0, None)
        self.assertTrue(raw)
        event = ctypes.c_void_p(raw)
        self.addCleanup(kernel.CloseHandle, event)
        os.set_handle_inheritable(raw, True)
        proc = self.launch(
            f"import ctypes as c,time;print(c.windll.kernel32.SetEvent(c.c_void_p({raw})),flush=True);time.sleep(.6)"
        )
        member = ctypes.c_int()
        self.assertTrue(
            kernel.IsProcessInJob(ctypes.c_void_p(proc._info.process), ctypes.c_void_p(proc._job), ctypes.byref(member))
        )
        self.assertTrue(member.value)
        self.assertEqual(proc.wait(5), 0)
        self.assertEqual(proc.stdout.read().strip(), b"0")
        self.assertEqual(kernel.WaitForSingleObject(event, 0), 258)

    def test_parallel_children_have_distinct_pipes_and_jobs(self):
        def run(i):
            p = self.launch(f"print({i})")
            self.assertEqual(p.wait(5), 0)
            return p.stdout.read().strip()

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(run, range(8))), [str(i).encode() for i in range(8)])

    def test_expired_deadline_during_setup_prevents_creation(self):
        original = self.mod.api.update_attribute

        def update(*args):
            time.sleep(0.03)
            return original(*args)

        with (
            patch.object(self.mod.api, "update_attribute", side_effect=update),
            patch.object(self.mod.api, "create_process") as spawn,
            self.assertRaises(LifecycleError) as caught,
        ):
            self.launch("pass", deadline=time.monotonic() + 0.02)
        self.assertEqual(caught.exception.code, "bounded-process-timeout")
        spawn.assert_not_called()

    def handle_count(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        value = ctypes.c_ulong()
        self.assertTrue(kernel.GetProcessHandleCount(ctypes.c_void_p(-1), ctypes.byref(value)))
        return value.value

    def test_handle_count_after_success_and_refusal(self):
        baseline = self.handle_count()
        for _ in range(4):
            with (
                self.subTest(),
                patch.object(self.mod.api, "set_job_info", return_value=0),
                self.assertRaises(LifecycleError),
            ):
                self.launch("pass")
            with self.subTest():
                p = self.launch("pass")
                self.assertEqual(p.wait(5), 0)
                p.close_handles()
                p.stdout.close()
                p.stderr.close()
        self.assertEqual(self.handle_count(), baseline)

    def nested_job(self):
        script = (
            "from agent_lifecycle.changesets.windows_job import WindowsJobProcess\n"
            "import os,sys,time,pathlib\n"
            "p=WindowsJobProcess()\n"
            "p.start([sys.executable,'-I','-c','import time;time.sleep(25)'],pathlib.Path.cwd(),dict(os.environ),False,time.monotonic()+6,None)\n"
            "pathlib.Path('pid.tmp').write_text(str(p.pid))\n"
            "os.replace('pid.tmp','child.pid')\n"
            "p.wait(27)\n"
        )
        proc = self.launch(
            f"import sys;sys.path.insert(0,{str(Path(self.mod.__file__).resolve().parents[2])!r})\n" + script
        )
        pid_file = self.root / "child.pid"
        end = time.monotonic() + 8
        while not pid_file.exists() and time.monotonic() < end and proc.poll() is None:
            time.sleep(0.02)
        self.assertTrue(pid_file.exists())
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x101000, 0, int(pid_file.read_text())))
        self.assertTrue(handle.value)
        self.addCleanup(kernel.CloseHandle, handle)
        member = ctypes.c_int()
        self.assertTrue(kernel.IsProcessInJob(handle, ctypes.c_void_p(proc._job), ctypes.byref(member)))
        self.assertTrue(member.value)
        self.assertEqual(kernel.WaitForSingleObject(handle, 0), 258)
        return proc, handle, kernel

    def test_parent_job_contains_nested_job_and_closing_it_reaps_both(self):
        proc, handle, kernel = self.nested_job()
        proc.close_handles()
        self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0)

    def test_timeout_and_kill_reap_nested_tree(self):
        proc, handle, kernel = self.nested_job()
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.wait(0.01)
        proc.kill()
        self.assertEqual(proc.wait(3), 1)
        self.assertEqual(proc.poll(), 1)
        self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0)

    def test_failed_termination_uses_kill_on_close(self):
        proc, handle, kernel = self.nested_job()
        with patch.object(self.mod.api, "terminate_job", return_value=0), self.assertRaises(LifecycleError):
            proc.kill()
        proc.close_handles()
        self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0)

    def test_failed_job_close_releases_all_handles_after_emergency_stop(self):
        baseline = self.handle_count()
        proc, handle, kernel = self.nested_job()
        original = self.mod.api.close_handle
        group = proc._job
        attempts = []

        def fail_first(h):
            if h == group:
                attempts.append(h)
                if len(attempts) == 1:
                    return 0
            return original(h)

        with (
            patch.object(self.mod.api, "close_handle", side_effect=fail_first),
            self.assertRaisesRegex(LifecycleError, "handle close"),
        ):
            proc.close_handles()
        self.assertEqual(attempts, [group, group])
        self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0)
        self.assertFalse(proc._info.thread or proc._info.process or proc._job)
        proc.close_handles()

        self.assertTrue(self.doCleanups())
        self.assertEqual(self.handle_count(), baseline)

    def test_first_close_failure_survives_failed_kill_and_second_close(self):
        baseline = self.handle_count()
        proc, handle, kernel = self.nested_job()
        original = self.mod._close
        first = LifecycleError("bounded-process-cleanup-failed", "first")
        failures = iter([first, LifecycleError("bounded-process-cleanup-failed", "second")])

        def fail_group(h):
            if h == proc._job:
                raise next(failures)
            original(h)

        with (
            patch.object(self.mod, "_close", side_effect=fail_group),
            patch.object(self.mod.api, "terminate_job", return_value=0),
            self.assertRaises(LifecycleError) as caught,
        ):
            proc.close_handles()
        self.assertIs(caught.exception, first)
        self.assertTrue(proc._job)
        proc.close_handles()
        self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0)
        self.assertTrue(self.doCleanups())
        self.assertEqual(self.handle_count(), baseline)

    def test_bare_command_uses_only_explicit_absolute_path_entries(self):
        child = self.root / "child"
        child.mkdir()
        git = Path(shutil.which("git"))
        for directory in (self.root, child):
            (directory / git.name).write_bytes(b"not executable")
        with contextlib.chdir(self.root):
            original = self.mod.api.create_process
            proc = self.mod.WindowsJobProcess()
            try:
                with patch.object(self.mod.api, "create_process", wraps=original) as create:
                    proc.start(
                        ["git", "--version"],
                        child,
                        {"PATH": ".;child;" + str(git.parent), "SYSTEMROOT": os.environ["SYSTEMROOT"]},
                        False,
                        time.monotonic() + 5,
                        None,
                    )
                self.assertEqual(Path(create.call_args.args[0]), git)
                self.assertEqual(proc.wait(4), 0)
                self.assertIn(b"git version", proc.stdout.read())
            finally:
                proc.close_handles()
                for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    if stream is not None:
                        stream.close()
            with self.assertRaises(FileNotFoundError):
                self.mod._application("git", {"PATH": ".;child"})

    def transport_handle_count(self):
        # The reader and transport form a cycle. Collect their Python lock
        # objects at both endpoints before comparing native handle counts.
        gc.collect()
        return self.handle_count()

    def test_transport_releases_retained_thread_and_process_handles(self):
        from agent_lifecycle.changesets.git_io import run_bounded_command

        for field in ("thread", "process"):
            baseline = self.transport_handle_count()
            owner = self.mod.WindowsJobProcess()
            original = self.mod.api.close_handle
            failed = []

            def transient(handle, name=field, failures=failed, child=owner, close=original):
                if handle == getattr(child._info, name) and not failures:
                    failures.append(handle)
                    return 0
                return close(handle)

            with (
                self.subTest(field=field),
                patch.object(self.mod, "WindowsJobProcess", return_value=owner),
                patch.object(self.mod.api, "close_handle", side_effect=transient),
                self.assertRaisesRegex(LifecycleError, "handle close"),
            ):
                run_bounded_command(
                    [sys.executable, "-I", "-c", "pass"],
                    cwd=self.root,
                    timeout_seconds=6,
                    max_stdout_bytes=128,
                )
            self.assertEqual(len(failed), 1)
            self.assertFalse(owner.has_handles)
            self.assertTrue(owner.stdout.closed)
            self.assertTrue(owner.stderr.closed)
            self.assertEqual(self.transport_handle_count(), baseline)

    def test_transport_keeps_primary_error_after_retained_group_and_stalled_pipe(self):
        from agent_lifecycle.changesets.git_io import BoundedProcess

        baseline = self.transport_handle_count()
        proc, handle, kernel = self.nested_job()
        with patch("agent_lifecycle.changesets.git_io._spawn", return_value=proc):
            transport = BoundedProcess(
                [sys.executable], cwd=self.root, deadline=time.monotonic() + 6, max_stdout_bytes=1024
            )
        self.addCleanup(transport.close)
        original = self.mod.api.close_handle

        def fail_job(h):
            return 0 if h == proc._job else original(h)

        with (
            patch.object(self.mod.api, "close_handle", side_effect=fail_job),
            patch.object(self.mod.api, "terminate_job", return_value=0),
            self.assertRaisesRegex(LifecycleError, "handle close") as caught,
        ):
            transport.close()
        self.assertTrue(proc.has_handles)
        self.assertFalse(transport.closed)
        self.assertTrue(any("Pipe cleanup failed" in note for note in caught.exception.__notes__))
        transport.close()
        self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0)
        self.assertFalse(proc.has_handles)
        self.assertTrue(transport.closed)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)
        self.assertFalse(any(thread.is_alive() for thread in transport.threads))
        self.assertTrue(self.doCleanups())
        del transport
        self.assertEqual(self.transport_handle_count(), baseline)
