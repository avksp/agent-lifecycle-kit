"""Use native transitions with explicit adoption/start prefixes for abbreviated fixtures."""

import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, write_json_create
from agent_lifecycle.planning.task_compatibility import build_task_plan_compatibility_receipt
from agent_lifecycle.workflow import apply_final_audit_outcome, rework_task, start_task
from agent_lifecycle.workflow.artifacts import artifact_identity
from agent_lifecycle.workflow.attempt_rework_budget import _require_evidence, recorded_rework_rounds
from agent_lifecycle.workflow.events import event_log_path, read_events
from agent_lifecycle.workflow.state import load_state
from tests.workflow.helpers import _write_canonical_fixture
from tests.workflow.test_final_audit_outcomes import _final_audit, _write_v4_state
from tests.workflow.test_task_execution import _prepare_rework_review


def _event(kind, **payload):
    return {"eventType": kind, "payload": payload}


class AttemptReworkBudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def _restart(self, path, revision):
        start_task(
            path,
            task_id="WS-01",
            operation_id="restart",
            expected_revision=revision,
            source_revision="source",
            reason="rework",
        )
        state = load_state(path)
        events = list(read_events(event_log_path(path, state)))
        adoption = _event("plan-adopted", planRevision=state["planRevision"], planDigest=state["planDigest"])
        return state, [adoption, *events]

    def test_occupied_first_slot_is_not_an_extra_round(self):
        path, review = _prepare_rework_review(self.root, max_attempts=3, occupy_first=True)
        rework_task(
            path,
            task_id="WS-01",
            operation_id="request",
            expected_revision=3,
            source_revision="source",
            review_path=review,
            finding_ids=["F-REWORK-1"],
            reason="fix",
        )
        state, events = self._restart(path, 4)
        task = state["tasks"][0]
        self.assertEqual(task["attempt"], 3)

        def count(sequence):
            return recorded_rework_rounds(path, state, task, dict(enumerate(sequence)))

        self.assertEqual(count(events), 1)
        restart = events[-1]
        repeated = {**restart, "payload": {**restart["payload"], "attempt": 2}}
        with self.assertRaises(LifecycleError):
            recorded_rework_rounds(path, state, {**task, "attempt": 2}, dict(enumerate([*events[:-1], repeated])))
        rework = events[-2]
        changed = {**rework, "payload": {**rework["payload"], "findingIds": ["different"]}}
        for extra in ([], [changed], [rework, rework]):
            with self.subTest(extra=len(extra)), self.assertRaises(LifecycleError):
                count(events[:-2] + extra + events[-1:])
        previous = events[:-1]
        adoption = _event(
            "plan-adopted",
            **events[0]["payload"],
            resetTasks=True,
            preserveAcceptedCompatible=True,
            taskCompatibilityReceipts=[{"taskId": "OTHER", "receiptDigest": "a" * 64}],
        )
        self.assertEqual(count([*previous, adoption, *events[1:]]), 1)
        adoption["payload"]["taskCompatibilityReceipts"].append({"taskId": "WS-01", "receiptDigest": "b" * 64})
        with self.assertRaises(LifecycleError):
            count([*previous, adoption, *events[1:]])
        (self.root / review).unlink()
        with self.assertRaises(LifecycleError):
            count(events)

    def test_final_rework_uses_selected_finding_for_this_task(self):
        path = _write_v4_state(self.root)
        state = load_state(path)
        task = state["tasks"][0]
        for name in ("result", "review"):
            value = {"status": "PASS", "verdict": "ACCEPTED"}
            write_json_create(self.root / (name + ".json"), value)
            task[name] = artifact_identity(self.root, name + ".json", value)
        _write_canonical_fixture(path, state)
        finding = {"id": "F-1", "status": "open", "severity": "HIGH", "taskId": "WS-01"}
        audit = _final_audit(state, status="FAIL", semantic_status="CHANGES_REQUIRED", findings=[finding])
        write_json_create(self.root / "audit.json", audit)
        apply_final_audit_outcome(
            path,
            operation_id="final",
            expected_revision=1,
            source_revision="source",
            final_audit_path="audit.json",
            verdict="REWORK",
            task_ids=["WS-01"],
            finding_ids=["F-1"],
            reason="fix",
        )
        state, events = self._restart(path, 2)
        events.insert(1, _event("task-started", taskId="WS-01", attempt=1))
        task = state["tasks"][0]
        self.assertEqual(recorded_rework_rounds(path, state, task, dict(enumerate(events))), 1)
        self._check_preservation(path, state, task, events)
        audit["findings"].append({**finding, "id": "F-2", "taskId": "OTHER"})
        write_json_create(self.root / "both.json", audit)
        scope = {
            "finalAudit": artifact_identity(self.root, "both.json", audit),
            "taskIds": ["WS-01", "OTHER"],
            "findingIds": ["F-1", "F-2"],
        }
        entry = task["attemptHistory"][0]
        _require_evidence(self.root, "final-audit-outcome-applied", scope, entry)
        with self.assertRaises(LifecycleError):
            _require_evidence(self.root, "final-audit-outcome-applied", scope, {**entry, "findingIds": ["F-2"]})

        for bad in ({"findingIds": ["F-1"]}, {"findingIds": ["F-1", "F-2", "unknown"]}):
            with self.assertRaises(LifecycleError):
                _require_evidence(self.root, "final-audit-outcome-applied", {**scope, **bad}, entry)
        finding["taskIds"] = ["WS-01", "OTHER"]
        audit["findings"] = [finding]
        write_json_create(self.root / "shared.json", audit)
        shared = {
            "finalAudit": artifact_identity(self.root, "shared.json", audit),
            "taskIds": ["WS-01"],
            "findingIds": ["F-1"],
        }
        with self.assertRaises(LifecycleError):
            _require_evidence(self.root, "final-audit-outcome-applied", shared, entry)

    def _check_preservation(self, path, state, task, events):
        previous = {**state, "planRevision": 0, "planDigest": "a" * 64}
        current = {k: state.get(k) for k in ("runId", "packageId", "planRevision", "planDigest", "sourceRevision")}
        receipt = build_task_plan_compatibility_receipt(
            previous_state=previous,
            current_plan=current,
            previous_task={**task, **task["attemptHistory"][0]},
            current_task=task,
        )
        preserved = {**task, "planCompatibilityReceipt": receipt}
        link = {"taskId": task["id"], "receiptDigest": receipt["receiptDigest"]}
        adoption = _event(
            "plan-adopted",
            **events[0]["payload"],
            resetTasks=True,
            preserveAcceptedCompatible=True,
            taskCompatibilityReceipts=[link],
        )
        prior = _event("plan-adopted", planRevision=0, planDigest=previous["planDigest"])
        history = dict(enumerate([prior, events[1], adoption, *events[2:]]))
        self.assertEqual(recorded_rework_rounds(path, state, preserved, history), 1)
        unlinked = {**adoption, "payload": {**adoption["payload"], "taskCompatibilityReceipts": []}}
        reordered = dict(enumerate([prior, unlinked, *events[1:]]))
        with self.assertRaisesRegex(LifecycleError, "lacks its adoption link"):
            recorded_rework_rounds(path, state, preserved, reordered)
        for invalid in (True, "d" * 64):
            link["receiptDigest"] = invalid
            with self.assertRaises(LifecycleError):
                recorded_rework_rounds(path, state, preserved, history)
