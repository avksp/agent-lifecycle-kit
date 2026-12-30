"""CLI preflight of managed evidence, before and during one attempt."""

import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7
from agent_lifecycle.workflow import start_task
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow.helpers import (
    _bind_managed_git_fixture,
    _initialize_managed_git_state,
    _write_canonical_fixture,
    _write_state,
)
from tests.workflow.test_git_meta_pins import _git


class TaskPreflightTests(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = parent / "controller"
        self.root.mkdir()
        self.path = _write_state(self.root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
        self.rev = _initialize_managed_git_state(self.root, self.path, linked=True)
        state = load_state(self.path)
        manifest = json.loads((self.root / state["manifestPath"]).read_bytes())
        task = state["tasks"][0]
        task["evidenceIds"] = ["EV-MANAGED"]
        manifest["workstreams"][0].update(evidenceIds=task["evidenceIds"], artifactPaths=task["artifactPaths"])
        manifest["acceptance"]["evidence"] = [
            {"id": "EV-MANAGED", "artifactPath": "work/EV-MANAGED.json", "description": "log"}
        ]
        _bind_managed_git_fixture(self.root, state, manifest)
        _write_canonical_fixture(self.path, state)

    def _check(self, *args, failure=False):
        journal = self.root / "events.jsonl"

        def contents():
            return self.path.read_bytes(), journal.read_bytes() if journal.exists() else None

        before = contents()
        code, result = _run_cli(["workflow", "task-preflight", "--state", str(self.path), "--task", "WS-01", *args])
        self.assertEqual(contents(), before)
        self.assertEqual(code, 2 if failure else 0, result)
        return result

    def _start(self, worker=None):
        return start_task(
            self.path,
            task_id="WS-01",
            source_revision=self.rev,
            operation_id="start",
            expected_revision=1,
            source_worktree=worker,
            reason="fixture",
        )

    def test_shared_tree_checks_inventory_before_start_and_during_execution(self):
        before = self._check("--path", "work/cmd.log")
        self.assertEqual(before["attempt"], 1)
        self.assertFalse(before["linked"])
        self.assertEqual(before["forecast"]["expectedReviewPath"], "work/WS-01/attempt-1/task-review.json")
        self.assertIn("work/cmd.log", json.dumps(before["forecast"]["conflicts"]))
        self.assertFalse((self.root / "work/cmd.log").exists())
        started = self._start()
        self.assertIn("EV-MANAGED", json.dumps(started["outputForecast"]["conflicts"]))
        self.assertNotIn(b"outputForecast", self.path.read_bytes())
        self.assertNotIn(b"outputForecast", (self.root / "events.jsonl").read_bytes())
        active = self._check("--path", "work/cmd.log")
        self.assertEqual(before["forecast"], active["forecast"])
        (self.root / "work/cmd.log").write_text("ignored")
        result = self._check(failure=True)
        self.assertEqual(result["code"], "task-ownership-violation")

    def test_active_linked_task_checks_ignored_files_only_in_product(self):
        worker = self.root.with_name("worker")
        _git(self.root, "worktree", "add", "-q", "--detach", str(worker), self.rev)
        self.assertNotIn("outputForecast", self._start(worker))
        (self.root / "work/cmd.log").write_text("ignored")
        linked = self._check("--path", "work/cmd.log")
        self.assertTrue(linked["linked"])
        self.assertFalse(linked["forecast"]["conflicts"])
        (worker / "work").mkdir()
        (worker / "work/cmd.log").write_text("ignored")
        self.assertEqual(self._check(failure=True)["code"], "task-ownership-violation")

    def test_existing_ignored_file_refuses_before_start(self):
        (self.root / "work/unknown.log").write_text("ignored")
        self.assertEqual(self._check(failure=True)["code"], "task-ownership-violation")
        self.assertEqual(load_state(self.path)["tasks"][0]["status"], "READY")

    def test_planned_review_must_match_attempt(self):
        result = self._check("--review", "work/wrong-review.json")
        self.assertIn("work/wrong-review.json", json.dumps(result["forecast"]["conflicts"]))

    def test_typed_receipt_is_conditional_and_log_uses_product_snapshot(self):
        from agent_lifecycle.workflow.evidence_forecast import forecast_outputs
        from tests.workflow.test_plan_ownership import _descriptor

        state = load_state(self.path)
        task = state["tasks"][0]
        manifest = json.loads((self.root / state["manifestPath"]).read_bytes())
        entry = manifest["acceptance"]["evidence"][0]
        entry.update(artifactPath="work/{attempt}/receipt.json", validation=_descriptor())

        def project(linked=False):
            return forecast_outputs(self.root, manifest, task, 2, extra_paths=[], review_path=None, linked=linked)

        report = project()
        self.assertFalse(report["conflicts"])
        by_path = {item["path"]: item["reason"] for item in report["entries"]}
        self.assertEqual(by_path["work/2/receipt.json"], "requires-validation")
        self.assertEqual(by_path["work/WS-01/attempt-2/task-review.json"], "requires-validation")
        entry["artifactPath"] = "work/WS-01/attempt-{attempt}/task-result.json"
        for linked in (False, True):
            with self.subTest(linked=linked):
                conflicts = project(linked)["conflicts"]
                self.assertEqual(
                    [(item["role"], item["reason"]) for item in conflicts], [("receipt", "duplicate-output")]
                )
        del entry["validation"]
        entry["artifactPath"] = "src/example.py"
        report = project()
        self.assertFalse(report["conflicts"])
        self.assertIn("include-in-snapshot", [item["reason"] for item in report["entries"]])

    def test_linked_start_checks_active_packet_and_index_before_attempt(self):
        from agent_lifecycle.contracts import LifecycleError

        worker = self.root.with_name("worker")
        _git(self.root, "worktree", "add", "-q", "--detach", str(worker), self.rev)
        state = load_state(self.path)
        journal = self.root / "events.jsonl"
        before = self.path.read_bytes(), journal.read_bytes() if journal.exists() else None
        for ref in (state["packetSet"], state["tasks"][0]["packet"]):
            with self.subTest(path=ref["path"]):
                path = self.root / ref["path"]
                saved = path.read_bytes()
                path.unlink()
                try:
                    with self.assertRaises(LifecycleError) as failure:
                        self._start(worker)
                    self.assertEqual(failure.exception.code, "archived-artifact-missing")
                    self.assertEqual(
                        (self.path.read_bytes(), journal.read_bytes() if journal.exists() else None), before
                    )
                finally:
                    path.write_bytes(saved)
        self._start(worker)
        self.assertEqual(load_state(self.path)["tasks"][0]["attempt"], 1)

    def test_linked_preflight_rejects_missing_active_packet_like_snapshot(self):
        worker = self.root.with_name("worker")
        _git(self.root, "worktree", "add", "-q", "--detach", str(worker), self.rev)
        self._start(worker)
        task = load_state(self.path)["tasks"][0]
        (self.root / task["packet"]["path"]).unlink()
        code, payload = _run_cli(["workflow", "task-snapshot", "--state", str(self.path), "--task", "WS-01"])
        self.assertNotEqual(code, 0, payload)
        self.assertEqual(self._check(failure=True)["code"], payload["code"])

    def test_invalid_evidence_ids_report_unavailable_without_crashing_start(self):
        state = load_state(self.path)
        state["tasks"][0]["evidenceIds"] = 1
        _write_canonical_fixture(self.path, state)
        self.assertEqual(self._check(failure=True)["code"], "evidence-contract-invalid")
        self.assertEqual(self._start()["outputForecast"], {"unavailable": "evidence-contract-invalid"})
