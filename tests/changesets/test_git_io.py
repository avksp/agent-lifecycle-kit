from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from agent_lifecycle.changesets import git, git_io
from agent_lifecycle.changesets.git_io import BoundedProcess, run_bounded_command
from agent_lifecycle.contracts import LifecycleError


class BoundedGitIOTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    @staticmethod
    def command(source: str) -> list[str]:
        return [sys.executable, "-c", source]

    def test_isolated_git_environment(self) -> None:
        parent = {"HOME": "home", "GIT_DIR": "repo", "GIT_CONFIG_GLOBAL": "personal", "GIT_CONFIG_NOSYSTEM": "0"}
        isolated = {"HOME": "home", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        flags = {"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
        for program, isolate, expected in (
            ("git", True, isolated | flags),
            ("git.exe", True, isolated | flags),
            ("git", False, parent | flags),
            ("python", True, parent),
        ):
            with (
                self.subTest(program=program, isolate=isolate),
                patch.dict(os.environ, parent, clear=True),
                patch.object(git_io, "_spawn", side_effect=OSError("stop")) as spawn,
            ):
                with self.assertRaisesRegex(OSError, "stop"):
                    run_bounded_command(
                        [program, "status"],
                        cwd=self.root,
                        timeout_seconds=3,
                        max_stdout_bytes=100,
                        isolate_git_environment=isolate,
                    )
                self.assertEqual(spawn.call_args.args[2], expected)
                self.assertEqual(dict(os.environ), parent)

    def test_changed_files_keeps_only_valid_windows_group_diagnostics(self) -> None:
        group = "bounded-process-group-unavailable"
        for code, stage, number, visible in (
            (group, "CreateJobObjectW", 8, True),
            (group, "SetInformationJobObject", 5, True),
            (group, "InitializeProcThreadAttributeList", 87, True),
            (group, "UpdateProcThreadAttribute", 6, True),
            (group, "AssignProcessToJobObject", 87, True),
            (group, "unexpected", 87, False),
            (group, "CreateJobObjectW", True, False),
            (group, "CreateJobObjectW", -1, False),
            (group, "CreateJobObjectW", 2**32, False),
            ("bounded-process-output-limit", "CreateJobObjectW", 8, False),
        ):
            with self.subTest(code=code, stage=stage, number=number):
                details = {"nativeStage": stage, "winError": number}
                cause = LifecycleError(code, "Synthetic failure", {**details, "extra": "private-value"})
                with (
                    patch.object(git, "run_bounded_command", side_effect=cause) as run,
                    self.assertRaises(LifecycleError) as caught,
                ):
                    git.changed_files(self.root)
                run.assert_called_once()
                error = caught.exception
                self.assertIs(error.__cause__, cause)
                self.assertEqual(error.code, "git-command-failed" if code == group else "git-output-limit")
                self.assertEqual(error.to_json()["details"], details if visible else {})
                trace = "".join(traceback.format_exception(error))
                self.assertNotIn("private-value", trace)
                self.assertEqual(f"nativeStage={stage}, winError={number}" in trace, visible)

    def test_launch_observer_failure_reaps_the_child(self) -> None:
        real_spawn = git_io._spawn
        children = []

        def capture_child(*args, **kwargs):
            child = real_spawn(*args, **kwargs)
            children.append(child)
            return child

        if os.name == "nt":
            from agent_lifecycle.changesets import windows_job
            children.append(windows_job.WindowsJobProcess())
            capture_launch = patch.object(windows_job, "WindowsJobProcess", return_value=children[0])
        else:
            capture_launch = patch.object(git_io, "_spawn", side_effect=capture_child)

        observer = Mock(side_effect=RuntimeError("observer failed"))
        with (
            capture_launch,
            self.assertRaisesRegex(RuntimeError, "observer failed"),
        ):
            run_bounded_command(
                self.command("import time; time.sleep(20)"), cwd=self.root, timeout_seconds=3,
                max_stdout_bytes=100, on_started=observer,
            )
        observer.assert_called_once_with()
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertTrue(children[0].stdout.closed)
        self.assertTrue(children[0].stderr.closed)

    def test_start_notification_is_once_and_precedes_transport(self) -> None:
        calls = []
        original = BoundedProcess._start_transport
        def begin(owner, *args, **kwargs):
            calls.append("transport")
            original(owner, *args, **kwargs)
        with patch.object(BoundedProcess, "_start_transport", begin):
            result = run_bounded_command(
                self.command("print(42)"), cwd=self.root, timeout_seconds=5,
                max_stdout_bytes=128, on_started=lambda: calls.append("created"),
            )
        self.assertEqual(result.stdout.strip(), b"42")
        self.assertEqual(calls, ["created", "transport"])

    def test_failed_spawn_never_notifies_or_retries(self) -> None:
        observer = Mock()
        with patch.object(git_io, "_spawn", side_effect=OSError("fixture")) as spawn, self.assertRaises(OSError):
            run_bounded_command(
                self.command("pass"), cwd=self.root, timeout_seconds=5,
                max_stdout_bytes=128, on_started=observer,
            )
        observer.assert_not_called()
        spawn.assert_called_once()

    def test_failed_pipe_close_does_not_skip_other_streams(self) -> None:
        process = Mock()
        for pipe in (process.stdout, process.stderr, process.stdin):
            pipe.closed = False
        process.stdout.close.side_effect = OSError("fixture")
        with (
            patch.object(git_io, "_spawn", return_value=process),
            patch.object(BoundedProcess, "_stop_child"),
            patch.object(BoundedProcess, "_start_transport", side_effect=RuntimeError("fixture")),
            self.assertRaises(LifecycleError) as caught,
        ):
            BoundedProcess(self.command("pass"), cwd=self.root, deadline=time.monotonic()+3,
                           max_stdout_bytes=128, writable=True)
        self.assertEqual(caught.exception.code, "bounded-process-cleanup-failed")
        for pipe in (process.stdout, process.stderr, process.stdin):
            pipe.close.assert_called_once_with()

    def test_both_pipes_are_drained_and_nonzero_exit_is_preserved(self) -> None:
        result = run_bounded_command(
            self.command("import os; os.write(2,b'e'*50000); os.write(1,b'o'*100000); raise SystemExit(7)"),
            cwd=self.root, timeout_seconds=3, max_stdout_bytes=100000,
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b"o" * 100000)
        self.assertEqual(result.stderr, b"e" * 50000)

    def test_missing_required_pipe_refuses_before_starting_transport_threads(self) -> None:
        real_spawn = git_io._spawn
        for pipe in ("stdin", "stdout", "stderr"):
            with self.subTest(pipe=pipe):
                children: list[subprocess.Popen[bytes]] = []

                def capture(*args, missing=pipe, captured=children, **kwargs):
                    child = real_spawn(*args, **kwargs)
                    getattr(child, missing).close()
                    setattr(child, missing, None)
                    captured.append(child)
                    return child

                with (
                    patch.object(git_io, "_spawn", side_effect=capture),
                    patch.object(git_io.threading, "Thread", side_effect=AssertionError("unexpected transport thread")),
                    self.assertRaises(LifecycleError) as refusal,
                ):
                    BoundedProcess(
                        self.command("import time; time.sleep(20)"),
                        cwd=self.root,
                        deadline=time.monotonic() + 4,
                        max_stdout_bytes=128,
                        writable=True,
                    )

                self.assertEqual(refusal.exception.code, "bounded-process-pipe-unavailable")
                self.assertIn("nextAction", refusal.exception.details)
                self.assertEqual(len(children), 1)
                self.assertIsNotNone(children[0].poll())

    def test_output_limits_interrupt_a_child_that_keeps_running(self) -> None:
        for stream, code in [(1, "bounded-process-output-limit"), (2, "bounded-process-stderr-limit")]:
            with self.subTest(stream=stream):
                started = time.monotonic()
                with self.assertRaises(LifecycleError) as raised:
                    run_bounded_command(
                        self.command(f"import os,time; os.write({stream},b'x'*200000); time.sleep(20)"),
                        cwd=self.root, timeout_seconds=4, max_stdout_bytes=128, max_stderr_bytes=128,
                    )
                self.assertEqual(raised.exception.code, code)
                self.assertLess(time.monotonic() - started, 2)

    def test_stalled_read_has_one_absolute_deadline_and_reaps_the_child(self) -> None:
        children: list[subprocess.Popen] = []
        real_spawn = git_io._spawn

        def capture(*args, **kwargs):
            child = real_spawn(*args, **kwargs)
            children.append(child)
            return child

        started = time.monotonic()
        with (
            patch("agent_lifecycle.changesets.git_io._spawn", side_effect=capture),
            self.assertRaises(LifecycleError) as raised,
        ):
            run_bounded_command(
                self.command("import time; time.sleep(20)"), cwd=self.root,
                timeout_seconds=0.15, max_stdout_bytes=128,
            )
        self.assertEqual(raised.exception.code, "bounded-process-timeout")
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        self.assertTrue(children[0].stdout.closed)
        self.assertTrue(children[0].stderr.closed)

    def test_unterminated_oversized_header_is_rejected_before_eof(self) -> None:
        started = time.monotonic()
        with BoundedProcess(
            self.command("import os,time; os.write(1,b'x'*1000); time.sleep(20)"),
            cwd=self.root, deadline=started + 3, max_stdout_bytes=2000,
        ) as child:
            with self.assertRaises(LifecycleError) as raised:
                child.stdout.readline(64)
            self.assertEqual(raised.exception.code, "bounded-process-line-limit")
        self.assertLess(time.monotonic() - started, 1.5)

    def test_short_body_is_returned_without_hanging(self) -> None:
        with BoundedProcess(
            self.command("import os; os.write(1,b'ab')"), cwd=self.root,
            deadline=time.monotonic() + 3, max_stdout_bytes=100,
        ) as child:
            self.assertEqual(child.stdout.read(3), b"ab")
            self.assertEqual(child.wait(), 0)

    def test_descendant_holding_pipes_is_reaped_even_after_the_direct_child_exits(self) -> None:
        if os.name == "nt":
            self._check_windows_descendant_exit()
            return
        source = (
            "import subprocess,sys; "
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); "
            "print('parent finished',flush=True)"
        )
        started = time.monotonic()
        with self.assertRaises(LifecycleError) as raised:
            run_bounded_command(
                self.command(source), cwd=self.root, timeout_seconds=0.2, max_stdout_bytes=100,
            )
        self.assertEqual(raised.exception.code, "bounded-process-timeout")
        self.assertLess(time.monotonic() - started, 1.5)

    def _check_windows_descendant_exit(self) -> None:
        # Job termination is asynchronous. Observe the actual sleeper before removing its cwd.
        import ctypes

        source = (
            "import subprocess,sys; "
            "subprocess.Popen([sys.executable,'-c','import os,time; print(os.getpid(),flush=True); time.sleep(20)'])"
        )
        started = time.monotonic()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = None
        try:
            with BoundedProcess(
                self.command(source), cwd=self.root, deadline=started + 0.8, max_stdout_bytes=100,
            ) as child:
                pid = int(child.stdout.readline(32).strip())
                handle = ctypes.c_void_p(kernel32.OpenProcess(0x00100000, 0, pid))  # SYNCHRONIZE
                self.assertTrue(handle.value)
                self.assertEqual(child.process.wait(timeout=0.4), 0)
                self.assertEqual(kernel32.WaitForSingleObject(handle, 0), 258)  # WAIT_TIMEOUT
                self.assertGreater(child.deadline - time.monotonic(), 0.05)
                with self.assertRaises(LifecycleError) as raised:
                    child.stdout.read_all()
                self.assertEqual(raised.exception.code, "bounded-process-timeout")
            remaining_ms = max(0, int((started + 1.4 - time.monotonic()) * 1000))
            self.assertEqual(kernel32.WaitForSingleObject(handle, remaining_ms), 0)
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            if handle:
                self.assertTrue(kernel32.CloseHandle(handle))

    def test_batch_requests_and_eof_share_the_deadline(self) -> None:
        source = "import sys\nfor line in sys.stdin.buffer:\n sys.stdout.buffer.write(line); sys.stdout.buffer.flush()"
        with BoundedProcess(
            self.command(source), cwd=self.root, deadline=time.monotonic() + 3,
            max_stdout_bytes=100, writable=True,
        ) as child:
            child.write_request(b"request\n")
            self.assertEqual(child.stdout.readline(20), b"request\n")
            child.write_request(None)
            self.assertEqual(child.stdout.read_all(), b"")
            self.assertEqual(child.wait(), 0)

    def test_blocked_request_writer_cannot_escape_the_deadline(self) -> None:
        started = time.monotonic()
        with self.assertRaises(LifecycleError) as raised, BoundedProcess(
            self.command("import time; time.sleep(20)"), cwd=self.root,
            deadline=started + 0.15, max_stdout_bytes=100, writable=True,
        ) as child:
            for _ in range(10000):
                child.write_request(b"x" * 1024)
        self.assertEqual(raised.exception.code, "bounded-process-timeout")
        self.assertLess(time.monotonic() - started, 1.5)

    def test_nonfinite_timing_and_invalid_limits_refuse_before_spawn(self) -> None:
        with patch("agent_lifecycle.changesets.git_io._spawn") as spawn:
            for value in [float("nan"), float("inf"), float("-inf"), 0, -1, True]:
                with self.subTest(value=str(value)), self.assertRaises(LifecycleError):
                    run_bounded_command(self.command("pass"), cwd=self.root, timeout_seconds=value, max_stdout_bytes=100)
            with self.assertRaises(LifecycleError):
                run_bounded_command(self.command("pass"), cwd=self.root, timeout_seconds=1, max_stdout_bytes=0)
            spawn.assert_not_called()


class WindowsGroupDiagnosticTests(unittest.TestCase):
    def test_existing_cli_envelope_and_continuation_blocker_keep_bounded_details(self) -> None:
        from agent_lifecycle.cli.main import main
        from agent_lifecycle.workflow.continuation import continue_workflow

        details = {"nativeStage": "AssignProcessToJobObject", "winError": 5}
        error = LifecycleError("bounded-process-group-unavailable", "Cannot own the Windows child group", details)
        stdout = io.StringIO()
        with redirect_stdout(stdout), patch("agent_lifecycle.cli.main.dispatch", side_effect=error):
            self.assertEqual(main(["version"]), 2)
        envelope = json.loads(stdout.getvalue())
        self.assertEqual(envelope["schemaVersion"], "agent-lifecycle-error.v1")
        self.assertEqual(envelope["code"], error.code)
        self.assertEqual(envelope["details"], details)
        with patch("agent_lifecycle.workflow.continuation.normalize_continuation_inputs", side_effect=error):
            receipt = continue_workflow(
                state_path=Path("missing-state.json"), manifest_path=Path("missing-manifest.json"),
                operation_id="unit-only-diagnostic", expected_revision=0, source_revision="unit-only", reason="unit-only",
            )
        self.assertEqual(receipt["schemaVersion"], "agent-workflow-continuation-receipt.v1")
        self.assertEqual(receipt["status"], "BLOCKED")
        self.assertEqual(receipt["blockers"][0]["context"], details)
        self.assertEqual(set(envelope["details"]), {"nativeStage", "winError"})

    def test_diagnostic_workflow_has_one_bounded_source_bound_job_and_fixed_modules(self) -> None:
        import textwrap

        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/ci-timing-control.yml").read_text()
        job = workflow.split("  release235-diagnostic-windows:", 1)[1].split("  release234-windows:", 1)[0]
        self.assertIn("if: inputs.mode == 'release-2-35-diagnostic'", job)
        self.assertIn("timeout-minutes: 20", job)
        self.assertIn("python-version: \"3.15\"", job)
        self.assertIn("inputs.mode != 'release-2-34' && inputs.mode != 'release-2-35-diagnostic'", workflow)
        self.assertEqual(workflow.count("$code = @'"), 2)
        self.assertIn("re.fullmatch(r\"[0-9a-f]{40}\", candidate)", job)
        self.assertIn("head == candidate == value[\"githubSha\"]", job)
        self.assertIn("2026-10-31T23:36:59Z", job)
        self.assertIn("ALK_EXTERNAL_CONSUMER_RECEIPTS", job)
        self.assertIn("\"PYTHONPATH\" not in receipt[\"env\"]", job)
        self.assertIn("\"PYTHONHOME\" not in receipt[\"env\"]", job)
        self.assertIn("if: always()", job)
        expected = ["tests.cli.test_external_consumer_contract", "tests.cli.test_plan_delta_commands", "tests.changesets.test_git_io"]
        self.assertIn("modules = " + json.dumps(expected), job)
        for variable in ("diagnosticBinding", "diagnosticRun"):
            source = textwrap.dedent(job.split("$" + variable + " = @'", 1)[1].split("'@", 1)[0])
            compile(source, variable, "exec")
        self.assertGreater(source.rfind("remaining ="), source.index("json.loads(subprocess.check_output"))


if __name__ == "__main__":
    unittest.main()
