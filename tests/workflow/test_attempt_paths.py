"""Check declared output locations before starting a paid attempt."""

import sys
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

from agent_lifecycle.contracts import LifecycleError, write_json_create
from agent_lifecycle.workflow import artifacts


class AttemptPathTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "Deep fixture requires descriptor-relative creation")
    def test_existing_deep_result_reserves_the_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            template = "work/{attempt}/" + "a" * 100 + ("/" + "b" * 100) * 10 + "/result.json"
            task = {"artifactPaths": {"result": template}, "attempt": 0}
            state = {"budgets": {"maxTaskAttempts": 2}}
            write_json_create(root / template.format(attempt=1), {"ok": True})
            self.assertEqual(artifacts.next_available_attempt(root / "state.json", state, task), 2)

    def test_process_limit_uses_rendered_utf16_length(self):
        root = PureWindowsPath("C:/work")
        for role in ("result", "review"):
            for length, enabled in ((259, False), (260, False), (260, True), (259, None)):
                prefix = "dir/" * 50 + "😀"
                name = prefix + "a" * (length - len(str(root / prefix)) - 1)
                with (
                    self.subTest(role=role, length=length, enabled=enabled),
                    patch.object(artifacts, "_long_paths_enabled", return_value=enabled),
                ):
                    if length >= 260 and enabled is False:
                        with self.assertRaises(LifecycleError) as caught:
                            artifacts._check_windows_output(root / name, role)
                        self.assertEqual(caught.exception.code, "task-output-path-too-long")
                    else:
                        artifacts._check_windows_output(root / name, role)

    def test_unknown_support_cannot_select_missing_long_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            template = "work/{attempt}/" + "dir/" * 70 + "review.json"
            task = {"artifactPaths": {"review": template}, "attempt": 0}
            with (
                patch.object(artifacts, "sys", platform="win32"),
                patch.object(artifacts, "_long_paths_enabled", return_value=None),
                self.assertRaises(LifecycleError) as caught,
            ):
                artifacts.next_available_attempt(root / "state.json", {}, task)
            self.assertEqual(caught.exception.code, "task-output-path-limit-unknown")
            self.assertEqual(list(root.iterdir()), [])

    def test_explicit_extended_path_does_not_require_opt_in(self):
        path = PureWindowsPath(r"\\?\C:\work") / ("dir/" * 70 + "result.json")
        with patch.object(artifacts, "_long_paths_enabled", side_effect=AssertionError):
            artifacts._check_windows_output(path, "result")
