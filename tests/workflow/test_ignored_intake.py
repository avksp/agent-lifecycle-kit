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

    def _add_second_task(self):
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

    def test_next_start_requires_the_existing_journal(self):
        self._add_second_task()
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

    def _keep_hashes_only(self):
        for key in ("path", "bytes", "sha256"):
            del self.state["packetSet"][key]
        for task in self.state["tasks"]:
            task["packet"] = {"sha256": task["packet"]["sha256"]}
        _write_canonical_fixture(self.path, self.state)

    def test_hash_only_inventory_accepts_only_verified_ignored_packets(self):
        from agent_lifecycle.workflow.reviews import build_current_task_change_set

        self._keep_hashes_only()
        before = self.path.read_bytes()
        paths = ("extra.txt", "work/workflow/task-packets/extra.json")
        for name in paths:
            (self.root / name).write_bytes(b"prior")
        with self.assertRaises(LifecycleError) as error:
            self.start()
        self.assertEqual(error.exception.code, "task-ownership-violation")
        self.assertEqual({item["path"] for item in error.exception.details["ownership"]["blockers"]}, set(paths))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.journal.exists())
        for name in paths:
            (self.root / name).unlink()
        self.start()
        snapshot = build_current_task_change_set(self.path, task_id="WS-01")
        self.assertEqual(snapshot["allChangedFiles"], [])

    def test_hash_only_inventory_refuses_changed_packet_or_index(self):
        packet = self.root / self.state["tasks"][0]["packet"]["path"]
        index = self.root / self.state["packetSet"]["path"]
        self._keep_hashes_only()
        before = self.path.read_bytes()
        for path in (index, packet):
            with self.subTest(name=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                with self.assertRaises(LifecycleError) as error:
                    self.start()
                self.assertEqual(error.exception.code, "task-ownership-violation")
                self.assertIn(
                    path.relative_to(self.root).as_posix(),
                    {b["path"] for b in error.exception.details["ownership"]["blockers"]},
                )
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(self.journal.exists())
                path.write_bytes(original)

    def test_hash_only_inventory_checks_whole_set_binding(self):
        self._keep_hashes_only()
        self.state["packetSet"]["packetSetHash"] = "f" * 64
        _write_canonical_fixture(self.path, self.state)
        before = self.path.read_bytes()
        with self.assertRaises(LifecycleError) as error:
            self.start()
        self.assertEqual(error.exception.code, "task-snapshot-packet-mismatch")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.journal.exists())

    def test_hash_only_inventory_requires_canonical_sibling_packet(self):
        self._add_second_task()
        sibling = self.root / self.state["tasks"][1]["packet"]["path"]
        self._keep_hashes_only()
        original = sibling.read_bytes()
        before = self.path.read_bytes()
        sibling.write_bytes(original + b" ")
        with self.assertRaises(LifecycleError) as error:
            self.start()
        self.assertEqual(error.exception.code, "task-ownership-violation")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.journal.exists())
        sibling.write_bytes(original)
        self.start()
        self.assertTrue(self.journal.is_file())

    def test_hash_only_packet_proof_never_hides_a_staged_file(self):
        import subprocess

        name = self.state["packetSet"]["path"]
        self._keep_hashes_only()
        subprocess.run(["git", "add", "-f", "--", name], cwd=self.root, check=True)
        before = self.path.read_bytes()
        with self.assertRaises(LifecycleError) as error:
            self.start()
        self.assertEqual(error.exception.code, "task-ownership-violation")
        self.assertEqual([b["path"] for b in error.exception.details["ownership"]["blockers"]], [name])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.journal.exists())
