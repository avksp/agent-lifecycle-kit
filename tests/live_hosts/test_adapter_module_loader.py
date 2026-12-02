from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from agent_lifecycle.contracts import LifecycleError  # noqa: E402
from agent_lifecycle.host_protocol.contracts import require_host_identifier  # noqa: E402
from tools.live_hosts import (  # noqa: E402
    claude_code_harness,
    codex_harness,
    cursor_harness,
    gemini_cli_harness,
    goose_harness,
    grok_build_harness,
    hermes_harness,
    kimi_code_harness,
    openinterpreter_harness,
    opencode_harness,
    pi_harness,
    qwen_code_harness,
)
from tools.live_hosts.adapter_module_loader import (  # noqa: E402
    live_identifier_blockers,
    live_identifier_gate,
    live_invocation_id,
    load_adapter_usage_normalizer,
    require_clean_worktree,
)
from tools.live_hosts.common import BudgetPolicy, CommandResult  # noqa: E402


class AdapterModuleLoaderTests(unittest.TestCase):
    def test_loader_binds_declared_adapter_local_module(self) -> None:
        normalizer = load_adapter_usage_normalizer("qwen-code", repository_root=ROOT)

        self.assertEqual(normalizer.adapter_id, "qwen-code")
        self.assertEqual(normalizer.status, "FIXTURE_ONLY")
        self.assertEqual(len(normalizer.digest), 64)
        self.assertTrue(callable(normalizer.parse_usage))

    def test_loader_rejects_invalid_adapter_id(self) -> None:
        with self.assertRaises(LifecycleError) as raised:
            load_adapter_usage_normalizer("../qwen-code", repository_root=ROOT)
        self.assertEqual(raised.exception.code, "invalid-adapter-id")

    def test_loader_rejects_symlinked_normalizer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter_root = root / "adapters/qwen-code"
            adapter_root.mkdir(parents=True)
            source_descriptor = json.loads((ROOT / "adapters/qwen-code/adapter.descriptor.json").read_text(encoding="utf-8"))
            (adapter_root / "adapter.descriptor.json").write_text(json.dumps(source_descriptor), encoding="utf-8")
            target = root / "outside.py"
            shutil.copy2(ROOT / "adapters/qwen-code/usage_normalizer.py", target)
            (adapter_root / "usage_normalizer.py").symlink_to(target)

            with self.assertRaises(LifecycleError) as raised:
                load_adapter_usage_normalizer("qwen-code", repository_root=root)

        self.assertEqual(raised.exception.code, "adapter-usage-normalizer-path")


def _codes(blockers: list[dict]) -> list[str]:
    return [blocker["code"] for blocker in blockers]


class LiveIdentifierBlockerTests(unittest.TestCase):
    def test_conforming_names_and_their_derived_ids_pass(self) -> None:
        self.assertEqual(live_invocation_id("codex", 1, "tool-execution"), "codex-tool-execution-live-01")
        self.assertEqual(live_identifier_blockers(host="codex", operations=["tool-execution", "x" * 50]), [])
        # The boundary: 50 characters is the longest codex name whose live id still fits in 64.
        self.assertEqual(len(live_invocation_id("codex", 1, "x" * 50)), 64)

    def test_malformed_names_are_rejected_and_reported_by_position(self) -> None:
        blockers = live_identifier_blockers(
            host="codex", operations=["install", "Install", "../escape", "run tests", "-install", "ok"]
        )

        self.assertEqual(_codes(blockers), ["invalid-host-operation"] * 4)
        for position, blocker in zip((2, 3, 4, 5), blockers, strict=True):
            self.assertTrue(blocker["message"].startswith(f"requiredOperations[{position}]: "), blocker["message"])

    def test_names_whose_derived_id_overflows_are_rejected(self) -> None:
        # A 64-character name is a conforming capability on its own ...
        self.assertEqual(require_host_identifier("a" * 64, "capability"), "a" * 64)
        # ... but "codex-" + name + "-live-01" is 78 characters, so the derived operationId is not.
        blockers = live_identifier_blockers(host="codex", operations=["a" * 64])

        self.assertEqual(_codes(blockers), ["invalid-host-operation"])
        self.assertTrue(
            blockers[0]["message"].startswith("requiredOperations[1]: derived invocation id: operationId"),
            blockers[0]["message"],
        )
        self.assertEqual(live_identifier_blockers(host="codex", operations=["b" * 50]), [])
        overflow = live_identifier_blockers(host="codex", operations=["b" * 51])
        self.assertEqual(_codes(overflow), ["invalid-host-operation"])
        # Longer host prefixes leave less room for the name: "openinterpreter-" + name + "-live-01".
        self.assertEqual(live_identifier_blockers(host="openinterpreter", operations=["b" * 40]), [])
        overflow = live_identifier_blockers(host="openinterpreter", operations=["b" * 41])
        self.assertEqual(_codes(overflow), ["invalid-host-operation"])

    def test_derived_ids_are_checked_with_their_real_position_and_the_harness_derivation(self) -> None:
        # Index 100 needs three digits, so a name that fits at index 01 overflows from index 100 on.
        blockers = live_identifier_blockers(host="codex", operations=["c" * 50] * 150)

        self.assertEqual(len(blockers), 51)
        self.assertTrue(
            blockers[0]["message"].startswith("requiredOperations[100]: derived invocation id"), blockers[0]["message"]
        )

        # A harness may append its own suffix; the gate then checks exactly what that derivation produces.
        def opencode_style(index: int, operation_name: str) -> str:
            return f"{live_invocation_id('opencode', index, operation_name)}-{'0' * 16}"

        self.assertEqual(live_identifier_blockers(host="opencode", operations=["d" * 30], invocation_id_for=opencode_style), [])
        self.assertEqual(_codes(live_identifier_blockers(host="opencode", operations=["d" * 31], invocation_id_for=opencode_style)), ["invalid-host-operation"])
        self.assertEqual(live_identifier_blockers(host="opencode", operations=["d" * 31]), [])


class LiveIdentifierGateTests(unittest.TestCase):
    def test_gate_checks_the_worktree_first_and_fails_closed_on_identifiers(self) -> None:
        events: list[str] = []

        def clean_worktree_checker(worktree: Path) -> dict:
            events.append(f"clean:{worktree.name}")
            return {"clean": True, "dirtyEntryCount": 0}

        def invocation_id_for(index: int, operation_name: str) -> str:
            events.append("derive")
            return live_invocation_id("codex", index, operation_name)

        blockers: list[dict] = []
        checks: list[dict] = []
        passed = live_identifier_gate(
            host="codex",
            operations=["Install", "ok"],
            blockers=blockers,
            checks=checks,
            worktree=Path("worktree"),
            clean_worktree_checker=clean_worktree_checker,
            invocation_id_for=invocation_id_for,
        )

        self.assertFalse(passed)
        self.assertEqual(events, ["clean:worktree", "derive"])
        self.assertEqual([check["name"] for check in checks], ["clean-worktree"])
        self.assertEqual(_codes(blockers), ["invalid-host-operation"])

    def test_gate_passes_conforming_identifiers(self) -> None:
        blockers: list[dict] = []
        checks: list[dict] = []
        passed = live_identifier_gate(
            host="codex",
            operations=["tool-execution", "x" * 50],
            blockers=blockers,
            checks=checks,
            worktree=Path("worktree"),
            clean_worktree_checker=lambda _: {"clean": True},
        )

        self.assertTrue(passed)
        self.assertEqual(blockers, [])
        self.assertEqual([check["status"] for check in checks], ["PASS"])

    def test_gate_records_worktree_blockers_without_hiding_the_identifier_verdict(self) -> None:
        # A missing or dirty worktree is a blocker of its own; it never decides the identifier verdict,
        # so the caller still collects its remaining input blockers exactly as before.
        for worktree, checker in ((None, lambda _: {"clean": True}), (Path("worktree"), lambda _: {"clean": False})):
            with self.subTest(worktree=worktree):
                blockers: list[dict] = []
                checks: list[dict] = []
                passed = live_identifier_gate(
                    host="codex",
                    operations=["install"],
                    blockers=blockers,
                    checks=checks,
                    worktree=worktree,
                    clean_worktree_checker=checker,
                )
                self.assertTrue(passed)
                self.assertEqual(_codes(blockers), ["BLOCKED_DIRTY_WORKTREE"])

        blockers: list[dict] = []
        passed = live_identifier_gate(
            host="codex",
            operations=["Install"],
            blockers=blockers,
            checks=[],
            worktree=None,
            clean_worktree_checker=lambda _: {"clean": True},
        )
        self.assertFalse(passed)
        self.assertEqual(_codes(blockers), ["BLOCKED_DIRTY_WORKTREE", "invalid-host-operation"])

    def test_require_clean_worktree_reports_missing_and_dirty_worktrees(self) -> None:
        blockers: list[dict] = []
        checks: list[dict] = []
        require_clean_worktree(blockers, checks, None, lambda _: {"clean": True})
        self.assertEqual(_codes(blockers), ["BLOCKED_DIRTY_WORKTREE"])
        self.assertEqual(checks, [])

        seen: list[Path] = []

        def dirty(worktree: Path) -> dict:
            seen.append(worktree)
            return {"clean": False, "dirtyEntryCount": 2}

        require_clean_worktree(blockers, checks, Path("worktree"), dirty)
        self.assertEqual(seen, [Path("worktree")])
        self.assertEqual(_codes(blockers), ["BLOCKED_DIRTY_WORKTREE"] * 2)
        self.assertEqual(checks, [{"name": "clean-worktree", "status": "FAIL", "details": {"clean": False, "dirtyEntryCount": 2}}])


# Every live-host-receipt entry point: the nine harnesses that run their own loop and the four that
# delegate to json_cli_harness.run_live_host_receipt. `extra` satisfies each harness's own prelive
# containment rules so the control case proves the gate lets valid identifiers through. Only Cursor
# and Hermes probe host auth, and they take that probe as the injectable ``auth_checker``.
AUTH_PROBING_HARNESSES = {"cursor", "hermes"}
LIVE_HARNESS_CASES: dict[str, tuple[object, dict[str, object], dict[str, object]]] = {
    "codex": (codex_harness, {"codex_bin": "codex"}, {}),
    "cursor": (cursor_harness, {"cursor_bin": "cursor"}, {}),
    "hermes": (hermes_harness, {"hermes_bin": "hermes"}, {}),
    "claude-code": (claude_code_harness, {"claude_bin": "claude"}, {}),
    "gemini-cli": (gemini_cli_harness, {"gemini_bin": "gemini"}, {}),
    "kimi-code": (kimi_code_harness, {"kimi_bin": "kimi"}, {}),
    "qwen-code": (qwen_code_harness, {"qwen_bin": "qwen"}, {}),
    "opencode": (opencode_harness, {"opencode_bin": "opencode"}, {}),
    "goose": (goose_harness, {}, {"goose_provider": "zai", "goose_model": "glm-5.2", "goose_no_profile": True}),
    "grok-build": (grok_build_harness, {}, {"grok_model": "grok-4.5"}),
    "openinterpreter": (openinterpreter_harness, {"interpreter_bin": "interpreter"}, {"interpreter_model": "glm-5.2"}),
    "pi": (pi_harness, {"pi_bin": "pi"}, {"pi_provider": "provider", "pi_model": "model-id"}),
}


class EveryHarnessUsesTheIdentifierGateTests(unittest.TestCase):
    def test_every_harness_refuses_bad_identifiers_before_auth_runner_or_write(self) -> None:
        for label, (harness, bin_kwargs, extra) in LIVE_HARNESS_CASES.items():
            for operations in (["Install"], ["a" * 64], ["install", "../escape"]):
                with self.subTest(harness=label, operations=operations), tempfile.TemporaryDirectory() as tmp:
                    report, runner_calls, auth_calls, json_files = self._run(label, harness, bin_kwargs, extra, Path(tmp), operations)

                    self.assertEqual(report["status"], "FAIL", report["blockers"])
                    self.assertIn("invalid-host-operation", {item["code"] for item in report["blockers"]})
                    self.assertNotIn("BLOCKED_HOST_AUTH", {item["code"] for item in report["blockers"]})
                    self.assertFalse(report["liveCallsStarted"])
                    self.assertEqual(runner_calls, [])
                    self.assertEqual(auth_calls, [])
                    # Only the baseline exists: no diagnostic, no receipt, no model-selection receipt.
                    self.assertEqual(json_files, ["baseline.json"])
                    self.assertFalse((Path(tmp) / "diagnostics").exists())
                    self.assertFalse((Path(tmp) / "receipts").exists())

    def test_every_harness_still_reaches_the_host_for_conforming_identifiers(self) -> None:
        for label, (harness, bin_kwargs, extra) in LIVE_HARNESS_CASES.items():
            with self.subTest(harness=label), tempfile.TemporaryDirectory() as tmp:
                report, runner_calls, auth_calls, _ = self._run(label, harness, bin_kwargs, extra, Path(tmp), ["tool-execution", "b" * 20])

                self.assertNotIn("invalid-host-operation", {item["code"] for item in report["blockers"]}, report["blockers"])
                # The fake runner fails on purpose, which only proves the live loop was entered. OpenCode
                # also routes its CLI discovery probes (``--version``/``--help``) through the runner.
                live_calls = [command for command in runner_calls if command[1:] != ["--version"] and command[-1:] != ["--help"]]
                self.assertTrue(report["liveCallsStarted"], report["blockers"])
                self.assertEqual(len(live_calls), 1)
                self.assertEqual(len(auth_calls), 1 if label in AUTH_PROBING_HARNESSES else 0)

    def _run(self, label: str, harness: object, bin_kwargs: dict[str, object], extra: dict[str, object], root: Path, operations: list[str]) -> tuple[dict, list[list[str]], list[str], list[str]]:
        baseline = root / "baseline.json"
        baseline.write_text(json.dumps({"requiredOperations": operations}), encoding="utf-8")
        runner_calls: list[list[str]] = []
        auth_calls: list[str] = []

        def runner(command: list[str], *_: object) -> CommandResult:
            runner_calls.append(command)
            if command[1:] == ["--version"]:
                return CommandResult(0, "1.19.3", "", 0.001)
            if command[-1:] == ["--help"]:
                from agent_lifecycle.host_protocol.opencode_compatibility import help_commands

                for arguments, markers in help_commands(1).values():
                    if command[1:] == arguments:
                        return CommandResult(0, " ".join([*markers, "--title", "--file", "--variant"]), "", 0.001)
            return CommandResult(1, "", "", 0.0)

        def auth_checker(binary: str) -> dict:
            auth_calls.append(binary)
            return {"authenticated": True}

        harness_kwargs: dict[str, object] = {
            "baseline_path": baseline,
            "worktree": root / "clean-worktree",
            "allow_live": True,
            "receipt_path": root / "receipts" / "receipt.json",
            "diagnostic_dir": root / "diagnostics",
            "budget_policy": BudgetPolicy(mode="metered", budget_cap_usd=1.0),
            "runner": runner,
            "clean_worktree_checker": lambda _: {"clean": True, "dirtyEntryCount": 0},
            **bin_kwargs,
            **extra,
        }
        if label in AUTH_PROBING_HARNESSES:
            harness_kwargs["auth_checker"] = auth_checker
        report = harness.run_live_host_receipt(**harness_kwargs)  # type: ignore[attr-defined]
        json_files = sorted(path.relative_to(root).as_posix() for path in root.rglob("*.json"))
        return report, runner_calls, auth_calls, json_files


if __name__ == "__main__":
    unittest.main()
