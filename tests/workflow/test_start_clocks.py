"""Clock evidence for explicit workflow and task starts."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3, WORKFLOW_STATE_V7
from agent_lifecycle.workflow import start_execution, start_task
from tests.workflow.helpers import _write_canonical_fixture, _write_state


class StartClockTests(unittest.TestCase):
    def _start(self, version):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = _write_state(root, phase="READY", schema_version=version)
        state = json.loads(path.read_bytes())
        state.update(createdAt=state["runStartedAt"], runStartedAt=None, runDeadlineAt=None)
        state["startMode"] = "approval-required"
        _write_canonical_fixture(path, state)
        with patch("agent_lifecycle.workflow.plan_adoption.now_iso", return_value="2026-07-22T01:00:00Z"):
            start_execution(path, operation_id="run", expected_revision=1, source_revision="source", reason="start")
        with patch("agent_lifecycle.workflow.state.now_iso", return_value="2026-07-22T01:10:00Z"):
            start_task(
                path,
                task_id="WS-01",
                operation_id="attempt",
                expected_revision=2,
                source_revision="source",
                reason="start",
            )
        events = [json.loads(line) for line in (root / "events.jsonl").read_bytes().splitlines()]
        self.assertEqual(
            [(e["eventType"], e["operationId"]) for e in events],
            [("execution-started", "run"), ("task-started", "attempt")],
        )
        return json.loads(path.read_bytes()), events[0]["payload"], events[1]["payload"]

    def test_v7_records_the_distinct_effective_start_clocks(self):
        state, run, attempt = self._start(WORKFLOW_STATE_V7)
        task = state["tasks"][0]
        self.assertEqual(state["runStartedAt"], "2026-07-22T01:00:00Z")
        self.assertEqual(task["attemptStartedAt"], "2026-07-22T01:10:00Z")
        for field, payload, owner, keys in (
            ("runClocks", run, state, ("runStartedAt", "runDeadlineAt")),
            ("attemptClocks", attempt, task, ("attemptStartedAt", "attemptDeadlineAt")),
        ):
            with self.subTest(field=field):
                self.assertEqual(payload.get(field), {key: owner[key] for key in keys})

    def test_legacy_start_events_keep_their_existing_shape(self):
        _, run, attempt = self._start(WORKFLOW_STATE_V3)
        self.assertNotIn("runClocks", run)
        self.assertNotIn("attemptClocks", attempt)
