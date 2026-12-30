"""Controller destinations and product writes must be disjoint before launch."""

import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow import start_task
from agent_lifecycle.workflow.artifacts import artifact_path
from tests.workflow.helpers import (
    _bind_managed_git_fixture,
    _initialize_managed_git_state,
    _write_canonical_fixture,
    _write_state,
)


class ProductSeparationTests(unittest.TestCase):
    def _prepare(self, indexed, write=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = _write_state(root, phase="RUNNING")
        rev = _initialize_managed_git_state(root, path)
        state = json.loads(path.read_bytes())
        task = state["tasks"][0]
        result = artifact_path(task, "result", 1)
        task["writes"] = [write or result]
        manifest = json.loads((root / state["manifestPath"]).read_bytes())
        manifest["workstreams"][0].update(writes=task["writes"], artifactPaths=task["artifactPaths"])
        _bind_managed_git_fixture(root, state, manifest)
        if not indexed:
            for key in ("path", "bytes", "sha256"):
                del state["packetSet"][key]
            task["packet"] = {"sha256": task["packet"]["sha256"]}
        _write_canonical_fixture(path, state)
        return path, rev

    def test_reserved_parent_and_descendant_refuse_without_charging(self):
        for write in ("work/WS-01/attempt-1", "work/workflow/task-packets", "run.state.json.storage/objects/out"):
            with self.subTest(write=write):
                path, rev = self._prepare(True, write)
                self._check_refusal(path, rev)

    def test_similarly_named_product_does_not_overlap(self):
        from agent_lifecycle.workflow.reviews import build_current_task_change_set

        write = "work/WS-01/attempt-1/task-result.json.notes"
        path, rev = self._prepare(True, write)
        start_task(
            path, task_id="WS-01", operation_id="start", expected_revision=1, source_revision=rev, reason="fixture"
        )
        product = path.parent / write
        product.parent.mkdir(parents=True, exist_ok=True)
        product.write_bytes(b"product")
        snapshot = build_current_task_change_set(path, task_id="WS-01")
        self.assertEqual(snapshot["changedFiles"], [write])

    def test_first_result_path_is_reserved_before_it_exists(self):
        for indexed in (True, False):
            with self.subTest(indexed=indexed):
                path, rev = self._prepare(indexed)
                self._check_refusal(path, rev)

    def _check_refusal(self, path, rev):
        before = path.read_bytes()
        with self.assertRaises(LifecycleError) as caught:
            start_task(
                path,
                task_id="WS-01",
                operation_id="start",
                expected_revision=1,
                source_revision=rev,
                reason="fixture",
            )
        self.assertEqual(caught.exception.code, "task-snapshot-runtime-overlap")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(path.with_name("events.jsonl").exists())

    def test_indexed_standalone_plan_reserves_the_same_result_path(self):
        path, rev = self._prepare(True)
        (path.parent / ".git").rename(path.parent / "fixture-git-metadata")
        self._check_refusal(path, rev)

    def test_linked_product_does_not_inherit_controller_paths(self):
        from tests.workflow.test_linked_attempt import LinkedAttemptTests

        case = LinkedAttemptTests()
        self.addCleanup(case.doCleanups)
        case._prepare()
        before = case.path.read_bytes()
        names = ["extra.txt", "work/private/extra", "run.state.json"]
        for name in names:
            path = case.worker / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"prior")
        code, response = case._start_linked_cli()
        self.assertEqual(code, 2, response)
        self.assertEqual(response["code"], "task-ownership-violation")
        blockers = response["details"]["ownership"]["blockers"]
        self.assertEqual({(b["path"], b["category"]) for b in blockers}, {(name, "unowned") for name in names})
        self.assertEqual(before, case.path.read_bytes())
        self.assertFalse((case.root / "events.jsonl").exists())
        for name in names:
            path = case.worker / name
            self.assertEqual(path.read_bytes(), b"prior")
            path.unlink()
        (case.root / "extra.txt").write_bytes(b"controller only")
        (case.worker / "src/example.py").write_bytes(b"value = 2")
        code, response = case._start_linked_cli()
        self.assertEqual(code, 0, response)
