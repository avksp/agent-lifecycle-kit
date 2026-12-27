"""Post-invocation checks must stop the current batch before a second call."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from tools.live_hosts import (
    claude_code_harness,
    codex_harness,
    cursor_harness,
    gemini_cli_harness,
    hermes_harness,
    opencode_harness,
    qwen_code_harness,
)
from tests.live_hosts.test_opencode_harness import _with_discovery
from tools.live_hosts.common import BudgetPolicy, CommandResult

CORE = Path(__file__).resolve().parents[2] / "conformance/core"


class HostWorktreeGuardTests(unittest.TestCase):
    def test_dirty_worktree_stops_live_and_calibration(self) -> None:
        for host, binary in (
            (gemini_cli_harness, "gemini"),
            (qwen_code_harness, "qwen"),
            (claude_code_harness, "claude"),
            (cursor_harness, "cursor"),
            (codex_harness, "codex"),
            (opencode_harness, "opencode"),
            (hermes_harness, "hermes"),
        ):
            for calibration in (False, True):
                with self.subTest(host=host.HOST, calibration=calibration), tempfile.TemporaryDirectory() as tmp:
                    self.check_batch(host, binary, calibration, Path(tmp))

    def test_dirty_discovery_blocks_opencode_before_model_call(self) -> None:
        for calibration in (False, True):
            with self.subTest(calibration=calibration), tempfile.TemporaryDirectory() as tmp:
                self.check_batch(opencode_harness, "opencode", calibration, Path(tmp), dirty_discovery=True)

    def check_batch(self, host, binary: str, calibration: bool, root: Path, *, dirty_discovery: bool = False) -> None:
        project = root / "project"
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        receipt = root / "receipt.json"
        calls = []

        def mutate(command, cwd=None):
            calls.append(command)
            (project / "unexpected.txt").write_text("synthetic", encoding="utf-8")
            if binary == "hermes":
                usage_file = Path(command[command.index("--usage-file") + 1])
                usage_file.write_text(json.dumps({"session_id": "test", "tokens": {"input": 10, "output": 5, "total": 15}}))
            usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
            stdout = json.dumps({"type": "result", "duration_ms": 100, "usage": usage})
            return CommandResult(0, stdout, "", 0.1)

        options = {
            f"{binary}_bin": binary,
            "worktree": project,
            "allow_live": True,
            "receipt_path": receipt,
            "diagnostic_dir": root / "diagnostics",
            "budget_policy": BudgetPolicy(mode="subscription", max_invocations=100, max_billable_tokens=10000),
            "runner": mutate,
        }
        if binary in {"cursor", "hermes"}:
            options["auth_checker"] = lambda _: {"authenticated": True}
        if binary == "opencode":
            discover = _with_discovery(mutate)

            def run_opencode(command):
                if dirty_discovery and command[1:] == ["--version"]:
                    (project / "unexpected.txt").write_text("synthetic", encoding="utf-8")
                return discover(command)

            options["runner"] = run_opencode
        if calibration:
            report = host.run_live_calibration(
                profile_path=CORE / "live-calibration-profile.v1.json",
                budget_targets_path=CORE / "budget-targets.v1.json",
                runs_per_scenario_cohort=1,
                **options,
            )
        else:
            report = host.run_live_host_receipt(baseline_path=CORE / "adapter-baseline.v1.json", **options)
        self.assertEqual(len(calls), 0 if dirty_discovery else 1)
        self.assertFalse(receipt.exists())
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("BLOCKED_WORKTREE_MUTATED", {item["code"] for item in report["blockers"]})
