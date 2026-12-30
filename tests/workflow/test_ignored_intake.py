"""Ignored product files in an indexed v7 workspace before task start."""

import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow import start_task
from tests.workflow.helpers import _initialize_managed_git_state, _write_canonical_fixture, _write_state
from tests.workflow.test_snapshot_binding import _bind_packets


class IgnoredIntakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = _write_state(self.root, phase="RUNNING")
        self.revision = _initialize_managed_git_state(self.root, self.path)
        self.state = json.loads(self.path.read_bytes())
        _bind_packets(self.root, self.state)
        _write_canonical_fixture(self.path, self.state)
        self.journal = self.root / self.state["eventLog"]

    def start(self):
        start_task(
            self.path,
            task_id="WS-01",
            operation_id="start",
            expected_revision=1,
            source_revision=self.revision,
            reason="intake",
        )

    def test_unowned_paths_refused_before_first_attempt(self):
        paths = ["work/private/extra", "work/workflow/task-packets/note.txt"]
        for name in paths:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"prior")
        before = self.path.read_bytes()
        with self.assertRaises(LifecycleError) as error:
            self.start()
        self.assertEqual(error.exception.code, "task-ownership-violation")
        blockers = error.exception.details["ownership"]["blockers"]
        self.assertEqual({(b["path"], b["category"]) for b in blockers}, {(name, "unowned") for name in paths})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.journal.exists())
        for name in paths:
            self.assertEqual((self.root / name).read_bytes(), b"prior")

    def test_ignored_task_output_and_frozen_files_allow_start(self):
        path = self.root / "src/ignored.txt"
        (self.root / ".git/info/exclude").write_bytes(b"/src/ignored.txt\n")
        path.write_bytes(b"product")
        self.start()
        self.assertEqual(json.loads(self.path.read_bytes())["tasks"][0]["attempt"], 1)
        self.assertEqual(path.read_bytes(), b"product")
        self.assertTrue(self.journal.is_file())

    def test_first_attempt_cannot_assume_an_existing_journal_is_empty(self):
        self.journal.write_bytes(b"{}\n")
        before = self.path.read_bytes()
        with self.assertRaises(LifecycleError):
            self.start()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.journal.read_bytes(), b"{}\n")

    def test_first_attempt_requires_absent_journal(self):
        self.journal.write_bytes(b"")
        before = self.path.read_bytes()
        with self.assertRaises(LifecycleError) as error:
            self.start()
        self.assertEqual(error.exception.code, "task-snapshot-journal-mismatch")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.journal.read_bytes(), b"")

    def test_next_start_requires_the_existing_journal(self):
        from tests.workflow.helpers import _bind_managed_git_fixture

        first = self.state["tasks"][0]
        second = dict(
            first,
            id="WS-02",
            writes=["docs"],
            artifactPaths={k: v.replace("WS-01", "WS-02") for k, v in first["artifactPaths"].items()},
        )
        self.state["tasks"].append(second)
        self.state["budgets"]["maxParallelTasks"] = 2
        manifest = json.loads((self.root / self.state["manifestPath"]).read_bytes())
        manifest["workstreams"].append(
            dict(manifest["workstreams"][0], id="WS-02", writes=second["writes"], artifactPaths=second["artifactPaths"])
        )
        _bind_managed_git_fixture(self.root, self.state, manifest)
        _write_canonical_fixture(self.path, self.state)
        self.start()
        before = self.path.read_bytes()
        journal = self.journal.read_bytes()
        args = dict(
            task_id="WS-02", operation_id="next", expected_revision=2, source_revision=self.revision, reason="parallel"
        )
        self.journal.unlink()
        with self.assertRaises(LifecycleError) as caught:
            start_task(self.path, **args)
        self.assertEqual(caught.exception.code, "task-snapshot-journal-mismatch")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.journal.exists())
        self.journal.write_bytes(journal)
        start_task(self.path, **args)
        self.assertEqual(json.loads(self.path.read_bytes())["tasks"][1]["attempt"], 1)

    def test_adopted_plan_requires_full_inventory_before_intake(self):
        from agent_lifecycle.workflow.plan_ownership import check_protected_intake

        state = dict(self.state, operationLedger={"adoption": {"eventType": "plan-adopted"}})
        before = self.path.read_bytes()
        with self.assertRaises(LifecycleError) as error:
            check_protected_intake(self.root, state, state["tasks"][0], 1, state_path=self.path)
        self.assertEqual(error.exception.code, "plan-manifest-identity-mismatch")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.journal.exists())
