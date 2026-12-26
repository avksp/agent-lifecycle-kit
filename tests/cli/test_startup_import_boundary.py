from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle import __version__
from agent_lifecycle.cli.main import main
from tests.cli.helpers import _write_state

ROOT = Path(__file__).resolve().parents[2]


class CliStartupImportBoundaryTests(unittest.TestCase):
    def _assert_module_family_absent(self, modules: set[str], family: str) -> None:
        self.assertFalse(
            any(name == family or name.startswith(family + ".") for name in modules),
            f"unexpected import family: {family}",
        )

    def _run_and_trace(self, argv: list[str], *, cwd: Path = ROOT) -> tuple[str, set[str]]:
        script = (
            "import json, sys\nfrom agent_lifecycle.cli.main import main\n"
            "try:\n    code=main(sys.argv[1:])\n"
            "finally:\n    print(json.dumps(sorted(sys.modules)), file=sys.stderr)\n"
            "raise SystemExit(code)\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [sys.executable, "-c", script, *argv], cwd=cwd, env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout, set(json.loads(result.stderr))

    def test_version_uses_small_parser_and_does_not_import_runtime_families(self) -> None:
        stdout, modules = self._run_and_trace(["version"])
        self.assertEqual(
            json.loads(stdout),
            {"schemaVersion": "agent-lifecycle-version.v1", "version": __version__},
        )
        for family in (
            "agent_lifecycle.cli.dispatch_contracts",
            "agent_lifecycle.contracts.schemas",
            "agent_lifecycle.planning",
        ):
            self._assert_module_family_absent(modules, family)
        self.assertNotIn("agent_lifecycle.neutrality.scanner", modules)
        self.assertNotIn("agent_lifecycle.adapter_sessions.launcher", modules)
        self.assertNotIn("agent_lifecycle.workflow.controller", modules)

    def test_plugin_check_skips_launch_and_plan_assessment(self) -> None:
        from tests.contracts.test_plugin_update_schemas import make_request

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "request.json").write_text(json.dumps(make_request(mode="off")), encoding="utf-8")
            stdout, modules = self._run_and_trace(["plugin-update", "check", "--request", "request.json"], cwd=root)
            self.assertEqual(json.loads(stdout)["status"], "OFF")
            self._assert_module_family_absent(modules, "agent_lifecycle.adapter_sessions")
            self.assertNotIn("agent_lifecycle.planning.update_impact", modules)

    def test_root_help_skips_nested_parser_families(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                stdout, modules = self._run_and_trace([flag])
                self.assertIn("workflow commands", stdout)
                for family in ("planning_parsers", "lifecycle_parsers", "adapter", "project"):
                    self.assertNotIn(f"agent_lifecycle.cli.{family}", modules)

    def test_named_help_skips_other_parser_families_and_dispatch_handlers(self) -> None:
        for argv, selected, unrelated in (
            (["plan", "--help"], "planning_parsers", "lifecycle_parsers"),
            (["workflow", "status", "--help"], "lifecycle_parsers", "planning_parsers"),
        ):
            with self.subTest(argv=argv):
                stdout, modules = self._run_and_trace(argv)
                self.assertIn("usage: agent-lifecycle " + " ".join(argv[:-1]), stdout)
                self.assertIn("agent_lifecycle.cli." + selected, modules)
                self.assertNotIn("agent_lifecycle.cli." + unrelated, modules)
                self.assertNotIn("agent_lifecycle.cli.adapter", modules)
                self.assertNotIn("agent_lifecycle.cli.project", modules)
                self.assertNotIn("agent_lifecycle.adapter_sessions.launcher", modules)
                self.assertNotIn("agent_lifecycle.workflow", modules)
                self.assertNotIn("agent_lifecycle.reporting.progress_hooks", modules)
                self.assertFalse(any(name.startswith("agent_lifecycle.cli.dispatch_") for name in modules))

    def test_full_parser_and_version_output_remain_compatible(self) -> None:
        code = main(["version"])
        self.assertEqual(code, 0)

    def test_workflow_read_commands_do_not_import_mutation_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = _write_state(Path(directory))
            before = state.read_bytes()
            for command in ("status", "next"):
                with self.subTest(command=command):
                    stdout, modules = self._run_and_trace(["workflow", command, "--state", str(state)])
                    payload = json.loads(stdout)
                    action = payload["nextAction"] if command == "status" else payload
                    self.assertEqual(action["type"], "launch-tasks")
                    self.assertEqual(action["taskIds"], ["WS-01"])
                    self.assertIn("agent_lifecycle.workflow.query", modules)
                    self.assertNotIn("agent_lifecycle.workflow.controller", modules)
                    self.assertNotIn("agent_lifecycle.workflow.task_transitions", modules)
                    self.assertNotIn("agent_lifecycle.cli.dispatch_lifecycle", modules)
                    self._assert_module_family_absent(modules, "agent_lifecycle.changesets")
            self.assertEqual(state.read_bytes(), before)
            self.assertFalse(state.with_name("events.jsonl").exists())

    def test_workflow_public_aliases_survive_explicit_submodule_import(self) -> None:
        script = """
import importlib, sys
import agent_lifecycle.workflow as workflow
if sys.argv[1] == 'controller-first':
    from agent_lifecycle.workflow import accept_task
else:
    importlib.import_module('agent_lifecycle.workflow.next_action')
from agent_lifecycle.workflow import next_action, run_managed_lifecycle_step, run_workflow_step
from agent_lifecycle.workflow.query import next_action as query_next_action
assert next_action is query_next_action
assert run_managed_lifecycle_step is run_workflow_step
assert all(name in dir(workflow) and callable(getattr(workflow, name)) for name in workflow.__all__)
namespace = {}
exec('from agent_lifecycle.workflow import *', namespace)
assert namespace['next_action'] is query_next_action
"""
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        for import_order in ("controller-first", "submodule-first"):
            with self.subTest(import_order=import_order):
                result = subprocess.run(
                    [sys.executable, "-c", script, import_order],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
