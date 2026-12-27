"""A disabled rework is historical evidence, never permission to retry."""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, canonical_bytes
from agent_lifecycle.workflow import plan_adoption, reviews
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow.test_plan_ownership import _audit_inputs


class PriorReworkTests(unittest.TestCase):
    def test_refusal_is_read_only_and_adoption_retains_open_findings(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            state, _, _, opts, name, _, rev = _audit_inputs(self, root, False, typed=True, visible_state=4)
            path = root / name
            review = json.loads(path.read_bytes())
            finding = {"id": "F1", "status": "open", "severity": "HIGH", "message": "correct result"}
            review.update(verdict="REWORK", findings=[finding])
            path.write_bytes(canonical_bytes(review) + b"\n")
            original = load_state(state)
            journal = root / "events.jsonl"
            before = state.read_bytes(), journal.read_bytes(), path.read_bytes()
            rc, response = _run_cli(
                [
                    "workflow",
                    "task-review-apply",
                    *opts,
                    "--review",
                    name,
                    "--expected-revision",
                    str(original["stateRevision"]),
                    "--operation-id",
                    "rework",
                    "--source-revision",
                    rev,
                    "--reason",
                    "fixture",
                ]
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(response["code"], "task-remediation-disabled")
            self.assertEqual((state.read_bytes(), journal.read_bytes(), path.read_bytes()), before)
            new = {"id": "WS-01", "attempt": 0, "remediationFindingIds": []}
            plan_adoption._archive_prior_snapshot(original)
            plan_adoption.retain_unapplied_rework(root, original, [new])
            previous = original["priorSnapshots"][-1]["tasks"][0]
            self.assertEqual(previous["unappliedRework"]["path"], name)
            self.assertIsNone(previous.get("review"))
            self.assertEqual(new["attempt"], 0)
            self.assertEqual(new["remediationFindingIds"], ["F1"])
            self.assertEqual(new["priorReworkFindingIds"], ["F1"])
            closed = dict(finding, status="closed", message="verified corrected output")
            for findings in ([], [finding], [closed, closed], [dict(closed, message=" ")]):
                with self.subTest(findings=findings), self.assertRaises(LifecycleError):
                    reviews._require_prior_rework_closure(new, {"findings": findings})
            reviews._require_prior_rework_closure(new, {"findings": [closed]})
            self.assertEqual((state.read_bytes(), journal.read_bytes(), path.read_bytes()), before)

    def test_pending_findings_survive_another_replacement_without_an_attempt(self):
        old = {"id": "WS-01", "status": "PENDING", "priorReworkFindingIds": ["F1"]}
        state = {"priorSnapshots": [{"tasks": [old]}]}
        new = {"id": "WS-01", "attempt": 0}
        plan_adoption.retain_unapplied_rework(Path.cwd(), state, [new])
        self.assertEqual(new["priorReworkFindingIds"], ["F1"])
        with self.assertRaises(LifecycleError) as caught:
            plan_adoption.retain_unapplied_rework(Path.cwd(), state, [])
        self.assertEqual(caught.exception.code, "prior-rework-unresolved")

    def test_a_review_for_another_result_cannot_be_archived_as_rework(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            state, _, _, _, name, *_ = _audit_inputs(self, root, False, typed=True, visible_state=4)
            path = root / name
            review = json.loads(path.read_bytes())
            review.update(verdict="REWORK", resultHash="a" * 64)
            path.write_bytes(canonical_bytes(review) + b"\n")
            original = load_state(state)
            plan_adoption._archive_prior_snapshot(original)
            with self.assertRaises(LifecycleError) as caught:
                plan_adoption.retain_unapplied_rework(root, original, [{"id": "WS-01"}])
            self.assertEqual(caught.exception.code, "task-review-lineage-mismatch")
            self.assertNotIn("unappliedRework", original["priorSnapshots"][-1]["tasks"][0])

    def test_newly_observed_rework_reserves_review_path_during_replacement(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            path, _, _, _, name, _, rev = _audit_inputs(self, root, False, typed=True, visible_state=4)
            review = json.loads((root / name).read_bytes())
            finding = {"id": "F1", "status": "open", "severity": "HIGH", "message": "correct result"}
            review.update(verdict="REWORK", findings=[finding])
            (root / name).write_bytes(canonical_bytes(review) + b"\n")
            before = {p: p.read_bytes() for p in (path, root / name, root / "events.jsonl")}
            state = load_state(path)
            paths = dict(state["tasks"][0]["artifactPaths"], result="fresh/{attempt}/result.json")
            task = {"id": "WS-01", "attempt": 0, "artifactPaths": paths}
            with self.assertRaises(LifecycleError) as caught:
                plan_adoption._replace_plan_state(
                    state,
                    state_path=path,
                    manifest_path=root / "plan.json",
                    manifest={},
                    digest="0" * 64,
                    revision=2,
                    root=root,
                    source_revision=rev,
                    start_mode="auto-after-freeze",
                    authorized_by="tester",
                    packet_set={},
                    tasks=[task],
                )
            self.assertEqual(caught.exception.code, "plan-artifact-history-conflict")
            self.assertEqual(caught.exception.details["paths"], [name])
            self.assertEqual({p: p.read_bytes() for p in before}, before)
