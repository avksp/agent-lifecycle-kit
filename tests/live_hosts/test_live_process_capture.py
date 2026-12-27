import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_lifecycle.contracts import LifecycleError
from tools.live_hosts import gemini_cli_harness, kimi_code_harness, opencode_harness, qwen_code_harness
from tools.live_hosts.common import BudgetPolicy, BudgetTracker, CommandResult, HarnessError

HOSTS = (gemini_cli_harness, kimi_code_harness, qwen_code_harness)


class LiveProcessCaptureTests(unittest.TestCase):
    def test_transport_limits_and_worktree(self) -> None:
        cwd = Path("example")
        for host in HOSTS:
            for timeout, expected in ((None, 600.0), (0, 0), (1.5, 1.5)):
                with self.subTest(host=host.HOST, timeout=timeout), patch.object(host, "run_direct_command") as run:
                    result = host.run_command_capture(["synthetic"], cwd=cwd, timeout_seconds=timeout)
                    run.assert_called_once_with(
                        ["synthetic"], cwd, expected, max_output_bytes=host._USAGE_NORMALIZER.max_artifact_bytes
                    )
                    self.assertIs(result, run.return_value)

    def test_only_verified_output_reaches_usage_parser(self) -> None:
        for host in HOSTS:
            for exit_code in (0, 17):
                command = [
                    sys.executable,
                    "-c",
                    f"import sys; print('usage'); print('detail', file=sys.stderr); sys.exit({exit_code})",
                ]
                with self.subTest(host=host.HOST, exit_code=exit_code):
                    result = host.run_command_capture(command, timeout_seconds=10)
                    self.assertEqual(result.returncode, exit_code)
                    self.assertEqual(
                        (result.stdout, result.stderr), ("usage\n", "detail\n") if not exit_code else ("", "")
                    )

    def test_live_budget_uses_the_calibration_total(self) -> None:
        policy = BudgetPolicy(mode="subscription", max_invocations=3, max_billable_tokens=16)
        for host in HOSTS:
            for counters, expected in (
                ({"input_tokens": 12, "output_tokens": 4}, 16),
                ({"input_tokens": 0, "output_tokens": 0}, 0),
                ({"input_tokens": 12}, None),
                ({"output_tokens": 4, "total_tokens": 15}, 15),
            ):
                with self.subTest(host=host.HOST, counters=counters):
                    payload = json.dumps({"type": "result", "usage": counters})
                    usage = host._USAGE_NORMALIZER.parse_usage(payload)
                    self.assertEqual(usage.to_calibration_usage().get("billableTokens"), expected)
                    tracker = BudgetTracker()
                    tracker.record(usage, policy)
                    self.assertEqual(tracker.billable_tokens, expected or 0)
                    if expected == 16:
                        with self.assertRaises(HarnessError):
                            policy.require_before_invocation(tracker)

    def test_prelaunch_failure_is_not_counted_as_a_live_call(self) -> None:
        self._check_failed_call(None)

    def test_invalid_terminal_preserves_started_call(self) -> None:
        for text in ('{"type":"init"}', '{"type":"error"}', "malformed"):
            with self.subTest(text=text):
                self._check_failed_call(text)

    def test_terminal_must_be_unique_and_last(self) -> None:
        end = '{"type":"result","usage":{"input_tokens":1,"contextBytes":64}}'
        for middle in ("", '{"type":"message"}\n'):
            text = end + "\n" + middle + end
            for host in HOSTS:
                with self.subTest(host=host.HOST, middle=middle), self.assertRaises(LifecycleError):
                    host._USAGE_NORMALIZER.parse_usage(text, direct_receipt=True)
            self._check_failed_call(text)

    def test_live_limits_include_partial_counts_and_elapsed_time(self) -> None:
        for key in ("input_tokens", "output_tokens"):
            text = json.dumps({"type": "result", "usage": {key: 20, "contextBytes": 64}})
            self._check_failed_call(text, budget=True)
            for host in HOSTS:
                policy = BudgetPolicy(mode="subscription", max_invocations=3, max_billable_tokens=25)
                tracker = BudgetTracker(invocations=1, billable_tokens=5)
                usage = host._usage_or_block(CommandResult(0, text, "", 0.25), policy, [], "partial")
                self.assertNotIn("billableTokens", usage.to_calibration_usage())
                tracker.record(usage, policy)
                self.assertEqual(tracker.billable_tokens, 25)
                with self.assertRaises(HarnessError):
                    policy.require_before_invocation(tracker)
        self._check_failed_call(
            '{"type":"result","duration_ms":100,"usage":{"input_tokens":1,"contextBytes":64}}',
            budget=True, elapsed=10,
        )

    def test_opencode_rejects_invalid_capture(self) -> None:
        from tests.live_hosts.test_opencode_harness import _with_discovery

        core = Path(__file__).resolve().parents[2] / "conformance/core"
        payload = b'{"type":"step_finish","tokens":{"input":3,"output":2,"total":5,"cumulativeContextBytes":64},"label":"X"}'
        control = opencode_harness.parse_opencode_jsonl(payload.decode())
        self.assertTrue(control.has_calibration_attestation)
        self.assertEqual(control.billable_tokens, 5)
        for stream in ("stdout", "stderr"):
            stdout = payload.replace(b"X", bytes([255])) if stream == "stdout" else payload
            stderr = bytes([255]) if stream == "stderr" else b""
            script = f"import os; os.write(1, {stdout!r}); os.write(2, {stderr!r})"
            result = opencode_harness.run_command_capture([sys.executable, "-c", script])
            self.assertTrue(result.process_started)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

            for calibration in (False, True):
                with self.subTest(stream=stream, calibration=calibration), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    runner = Mock(return_value=result)
                    options = dict(
                        opencode_bin="opencode", worktree=root, allow_live=True,
                        receipt_path=root / "receipt.json", diagnostic_dir=root / "diagnostics",
                        budget_policy=BudgetPolicy(mode="local", max_invocations=100, max_wall_seconds=10),
                        runner=_with_discovery(runner), clean_worktree_checker=lambda _: {"clean": True},
                    )
                    if calibration:
                        report = opencode_harness.run_live_calibration(
                            profile_path=core / "live-calibration-profile.v1.json",
                            budget_targets_path=core / "budget-targets.v1.json",
                            runs_per_scenario_cohort=1, **options,
                        )
                    else:
                        report = opencode_harness.run_live_host_receipt(
                            baseline_path=core / "adapter-baseline.v1.json", **options
                        )
                    self.assertEqual(report["status"], "FAIL")
                    self.assertTrue(report["liveCallsStarted"])
                    runner.assert_called_once()
                    self.assertEqual(report["budgetUsage"]["billableTokens"], 0)
                    self.assertFalse((root / "receipt.json").exists())

    def _check_failed_call(self, text: str | None, *, budget: bool = False, elapsed: float = 0.25) -> None:
        core = Path(__file__).resolve().parents[2] / "conformance/core"
        for host, binary in zip(HOSTS, ("gemini", "kimi", "qwen"), strict=True):
            for calibration in (False, True):
                with self.subTest(host=host.HOST, calibration=calibration), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    project = root / "project"
                    subprocess.run(["git", "init", "-q", str(project)], check=True)
                    options = {
                        f"{binary}_bin": str(root / "absent"),
                        "worktree": project,
                        "allow_live": True,
                        "receipt_path": root / "receipt.json",
                        "diagnostic_dir": root / "diagnostics",
                        "budget_policy": BudgetPolicy(
                            mode="subscription", max_invocations=100, max_billable_tokens=16, max_wall_seconds=5
                        ),
                    }
                    if text is not None:
                        runner = Mock(return_value=CommandResult(0, text, "", elapsed))
                        options["runner"] = runner
                    if calibration:
                        report = host.run_live_calibration(
                            profile_path=core / "live-calibration-profile.v1.json",
                            budget_targets_path=core / "budget-targets.v1.json",
                            runs_per_scenario_cohort=1,
                            **options,
                        )
                    else:
                        report = host.run_live_host_receipt(baseline_path=core / "adapter-baseline.v1.json", **options)
                    self.assertEqual(report["status"], "FAIL")
                    code = "BLOCKED_BUDGET_EXHAUSTED" if budget else f"{host.HOST}-live-invocation-failed"
                    self.assertIn(code, {b["code"] for b in report["blockers"]})
                    self.assertIs(report["liveCallsStarted"], text is not None)
                    if text is not None:
                        runner.assert_called_once()
                    self.assertFalse((root / "receipt.json").exists())
