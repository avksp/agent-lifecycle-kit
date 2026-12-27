import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.live_hosts import gemini_cli_harness, kimi_code_harness, qwen_code_harness
from tools.live_hosts.common import BudgetPolicy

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

    def test_prelaunch_failure_is_not_counted_as_a_live_call(self) -> None:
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
                    self.assertIs(report["liveCallsStarted"], False)
                    self.assertFalse((root / "receipt.json").exists())
