"""Preflight retained task paths before replacing a frozen plan."""

import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, write_json_create
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3, WORKFLOW_STATE_V7
from agent_lifecycle.workflow import adopt_plan
from agent_lifecycle.workflow.artifacts import artifact_identity
from tests.workflow.helpers import _write_canonical_fixture, _write_state
from tests.workflow.test_plan_adoption import _current_bundle, _write_authority_bundle


class AdoptionPathsTest(unittest.TestCase):
    def test_reset_refuses_registered_output_without_mutating_old_run(self):
        for schema_version in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            with self.subTest(schema_version=schema_version), tempfile.TemporaryDirectory() as tmp:
                self._assert_reset_refuses_registered_output(Path(tmp), schema_version)

    def _assert_reset_refuses_registered_output(self, root, schema_version):
        state_path = _write_state(root, phase="RUNNING", schema_version=schema_version)
        state = json.loads(state_path.read_bytes())
        task = state["tasks"][0]
        result_path = task["artifactPaths"]["result"].replace("{attempt}", "1")
        result = {"taskId": task["id"], "attempt": 1}
        write_json_create(root / result_path, result)
        task.update(status="VERIFYING", attempt=1, result=artifact_identity(root, result_path, result))
        if schema_version == WORKFLOW_STATE_V7:
            _write_canonical_fixture(state_path, state)
            manifest_path = _current_bundle(root)
        else:
            state_path.write_text(json.dumps(state))
            manifest_path = _write_authority_bundle(root)
        before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        for _ in range(2):
            with self.assertRaises(LifecycleError) as caught:
                adopt_plan(
                    state_path,
                    manifest_path=manifest_path,
                    operation_id="reset",
                    expected_revision=1,
                    source_revision="source",
                    reset_tasks=True,
                    start_mode="approval-required" if schema_version == WORKFLOW_STATE_V7 else "auto-after-freeze",
                    authorized_by=None if schema_version == WORKFLOW_STATE_V7 else "tester",
                )
            self.assertEqual(caught.exception.code, "plan-artifact-history-conflict")
            self.assertIn(result_path, caught.exception.details["paths"])
            self.assertEqual({p: p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)

    def test_older_snapshot_matches_across_tasks_roles_and_attempt_history(self):
        from agent_lifecycle.workflow.adoption_paths import registered_outputs, require_available_revision_paths

        paths = {"result": "out/{attempt}/result.json", "review": "out/{attempt}/review.json"}
        task = {"id": "WS-02", "status": "PENDING", "artifactPaths": paths}
        prior = {"id": "WS-01", "attemptHistory": [{"result": {"path": "out/1/review.json"}}]}
        state = {"tasks": [], "priorSnapshots": [{"tasks": [prior]}]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(LifecycleError) as caught:
                require_available_revision_paths(registered_outputs(state, root), [task], 1)
            self.assertEqual(caught.exception.code, "plan-artifact-history-conflict")
            require_available_revision_paths(registered_outputs(state, root), [task], 2)
            require_available_revision_paths(registered_outputs(state, root), [dict(task, status="ACCEPTED")], 1)
            state["tasks"] = [{"id": "WS-03", "review": {"path": "out/2/result.json"}}]
            with self.assertRaises(LifecycleError) as both:
                require_available_revision_paths(registered_outputs(state, root), [task], 2)
            self.assertEqual(sorted(both.exception.details["paths"]), ["out/1/review.json", "out/2/result.json"])

    def test_archived_unapplied_review_reserves_only_the_occupied_attempt(self):
        from agent_lifecycle.workflow.adoption_paths import registered_outputs, require_available_revision_paths

        prior = {"unappliedRework": {"path": "out/1/review.json"}}
        state = {"tasks": [], "priorSnapshots": [{"tasks": [prior]}]}
        task = {
            "id": "WS-02",
            "artifactPaths": {"result": "new/{attempt}/result.json", "review": "out/{attempt}/review.json"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            retained = registered_outputs(state, Path(tmp))
            with self.assertRaises(LifecycleError) as caught:
                require_available_revision_paths(retained, [task], 1)
            self.assertEqual(caught.exception.code, "plan-artifact-history-conflict")
            require_available_revision_paths(retained, [task], 2)
