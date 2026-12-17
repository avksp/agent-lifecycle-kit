"""The public CLI must defer to approved stage bindings without starting a host."""

from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.adapter_sessions import stage_launch
from tests.adapter_sessions.test_stage_launch import write_fixture
from tests.cli.helpers import _run_cli


class StartStageSelectionTests(unittest.TestCase):
    def test_review_uses_stage_adapter_without_a_global_default(self) -> None:
        for adapter in ("codex", "new-agent"):
            with self.subTest(adapter=adapter), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                root = Path.cwd()
                profile, entry, _ = write_fixture(root, adapter=adapter)
                profile.pop("defaultAdapter")
                profile["stages"] = {"review": {"executionBindingRefs": ["primary"]}}
                (root / ".alk/project-profile.json").write_text(json.dumps(profile), encoding="utf-8")
                inspected = stage_launch.inspect_binding(root, entry)
                inspected["availability"]["status"] = "PASS"  # Synthetic cached observation.
                args = ["start", "--mode", "review", "--text", "Review this task"]
                with patch.object(stage_launch, "inspect_binding", return_value=inspected):
                    for flags in ([], ["--adapter", ""], ["--adapter", "  "], ["--adapter", adapter]):
                        code, result = _run_cli(args + flags)
                        self.assertEqual(code, 0, result)
                        self.assertEqual(result["status"], "REVIEW_REQUIRED")
                        self.assertEqual(result["effectiveProfile"]["defaultAdapter"], adapter)
                        self.assertFalse(result["hostLaunchStarted"])
                        self.assertFalse(result["modelCallsStarted"])
                    code, error = _run_cli(args + ["--adapter", "other"])
                    self.assertNotEqual(code, 0)
                    self.assertEqual(error["code"], "stage-binding-cli-conflict")
                    _, blocked = _run_cli(args + ["--host-launch-profile", entry["launchProfile"]["path"]])
                    self.assertEqual(blocked["blockers"][0]["code"], "start-launch-arguments-incomplete")

    def test_implementation_still_requires_frozen_task_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            profile, entry, _ = write_fixture(root, adapter="new-agent")
            profile["defaultAdapter"] = None
            (root / ".alk/project-profile.json").write_text(json.dumps(profile), encoding="utf-8")
            inspected = stage_launch.inspect_binding(root, entry)
            inspected["availability"]["status"] = "PASS"
            with patch.object(stage_launch, "inspect_binding", return_value=inspected):
                code, error = _run_cli(["start", "--mode", "implement", "--text", "Do the task"])
            self.assertNotEqual(code, 0)
            self.assertEqual(error["code"], "stage-binding-native-input-required")
