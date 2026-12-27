import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools.live_hosts import gemini_cli_harness, kimi_code_harness, qwen_code_harness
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

    def _check_failed_call(self, text: str | None) -> None:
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
                            mode="subscription", max_invocations=100, max_billable_tokens=10000
                        ),
                    }
                    if text is not None:
                        runner = Mock(return_value=CommandResult(0, text, "", 0.25))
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
                    self.assertIn(f"{host.HOST}-live-invocation-failed", {b["code"] for b in report["blockers"]})
                    self.assertIs(report["liveCallsStarted"], text is not None)
                    if text is not None:
                        runner.assert_called_once()
                    self.assertFalse((root / "receipt.json").exists())
