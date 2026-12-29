"""Separate command duration from storage deadlines without echoing command inputs."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts.workflow_storage_context import StorageOperation
from agent_lifecycle.contracts.workflow_storage_io import check_deadline
from tests.cli.helpers import _run_cli


class StorageDeadlineTests(unittest.TestCase):
    def test_command_stage_and_source_have_separate_clocks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            private = str(root / "private-state.json")
            state = ["--state", private]
            task = ["--task", "private-task", "--review", private]
            transition = [
                "--operation-id",
                "private-operation",
                "--expected-revision",
                "1",
                "--source-revision",
                "private-revision",
                "--reason",
                "private-reason",
            ]
            cases = (
                (
                    ["audit", "implementation", *state, *task, "--manifest", private, "--result", private],
                    "check_deadline",
                ),
                (["workflow", "task-review-apply", *state, *task, *transition], "StorageOperation.check"),
                (
                    ["workflow", "finalize", *state, *transition, "--final-audit", private, "--proof", private],
                    "check_deadline",
                ),
            )
            for argv, source in cases:
                with self.subTest(command=argv[:2]):
                    self._check_timeout(root, argv, source)

    def _check_timeout(self, root, argv, source):
        def expire(*_):
            if source == "check_deadline":
                check_deadline(0.0)
            StorageOperation(root, deadline=0.0).check()

        with (
            patch("agent_lifecycle.cli.main.time") as clock,
            patch("agent_lifecycle.cli.main.dispatch", side_effect=expire),
        ):
            clock.monotonic.side_effect = (10.0, 43.125)
            code, error = _run_cli(argv)
        self.assertEqual(code, 2)
        self.assertEqual(error["code"], "workflow-storage-deadline-exceeded")
        details = error["details"]
        self.assertEqual(details["deadlineSource"], source)
        self.assertEqual(details["commandStage"], " ".join(argv[:2]))
        self.assertEqual(details["commandElapsedSeconds"], 33.125)
        self.assertNotIn("private-", json.dumps(error))
        self.assertNotIn(json.dumps(str(root))[1:-1], json.dumps(error))
        if source == "StorageOperation.check":
            self.assertGreaterEqual(details["elapsedSeconds"], 0)
            self.assertEqual(details["publications"], [])
        else:
            self.assertNotIn("elapsedSeconds", details)

    def test_review_deadline_before_state_load_preserves_authority(self):
        from tests.workflow.helpers import _write_state

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            state = _write_state(root, phase="RUNNING")
            before = state.read_bytes()
            with patch("agent_lifecycle.contracts.workflow_state_authority.IO_DEADLINE_SECONDS", 0):
                code, error = _run_cli(
                    [
                        "workflow",
                        "task-review-apply",
                        "--state",
                        str(state),
                        "--task",
                        "WS-01",
                        "--review",
                        "private-review.json",
                        "--reason",
                        "private-reason",
                        "--operation-id",
                        "private-operation",
                        "--expected-revision",
                        "1",
                        "--source-revision",
                        "source",
                    ]
                )
            self.assertEqual(code, 2, error)
            self.assertEqual(error["code"], "workflow-storage-deadline-exceeded")
            self.assertEqual(error["details"]["deadlineSource"], "check_deadline")
            self.assertEqual(error["details"]["commandStage"], "workflow task-review-apply")
            self.assertGreaterEqual(error["details"]["commandElapsedSeconds"], 0)
            self.assertNotIn(json.dumps(str(root))[1:-1], json.dumps(error))
            self.assertNotIn("private-", json.dumps(error))
            self.assertEqual(state.read_bytes(), before)
            self.assertFalse((root / "events.jsonl").exists())
