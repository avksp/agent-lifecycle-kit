"""Validate explicit v7 workflow fixtures across run phases."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

from agent_lifecycle.contracts import write_json_create
from agent_lifecycle.contracts.canonical import canonical_bytes
from agent_lifecycle.contracts.workflow_state_schemas import (
    RUN_PHASES,
    WORKFLOW_STATE_SCHEMAS,
    WORKFLOW_STATE_V3,
    WORKFLOW_STATE_V7,
    validate_workflow_state,
)
from agent_lifecycle.workflow import commit_task_result, start_task
from agent_lifecycle.workflow.state import load_state
from tests.workflow.helpers import _fresh_result, _initialize_managed_git_state, _write_state


class WorkflowFixtureSchemaTests(unittest.TestCase):
    def test_write_state_defaults_to_canonical_v7_and_explicit_v3_remains_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_state(Path(tmp), phase="RUNNING")
            raw = path.read_bytes()
            state = json.loads(raw)
            self.assertEqual(state["schemaVersion"], WORKFLOW_STATE_V7)
            self.assertEqual(raw, canonical_bytes(state) + b"\n")
            self.assertIs(validate_workflow_state(state, allow_legacy=False), state)

        with tempfile.TemporaryDirectory() as tmp:
            path = _write_state(Path(tmp), phase="RUNNING", schema_version=WORKFLOW_STATE_V3)
            state = json.loads(path.read_bytes())
            self.assertEqual(state["schemaVersion"], WORKFLOW_STATE_V3)

    def test_write_state_v7_loads_and_validates_for_every_phase(self) -> None:
        validator = Draft202012Validator(WORKFLOW_STATE_SCHEMAS[WORKFLOW_STATE_V7])
        for phase in sorted(RUN_PHASES):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                path = _write_state(Path(tmp), phase=phase, schema_version=WORKFLOW_STATE_V7)
                raw = path.read_bytes()
                state = json.loads(raw)
                self.assertEqual(state["phase"], phase)
                self.assertEqual(raw, canonical_bytes(state) + b"\n")
                validator.validate(state)
                self.assertIs(validate_workflow_state(state, allow_legacy=False), state)
                self.assertEqual(load_state(path), state)

    def test_managed_v7_fixture_loads_and_commits_task_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            source_revision = _initialize_managed_git_state(root, state_path)
            state = load_state(state_path)
            self.assertEqual(state["schemaVersion"], WORKFLOW_STATE_V7)
            self.assertEqual(state["sourceRevision"], source_revision)
            self.assertEqual(state_path.read_bytes(), canonical_bytes(state) + b"\n")

            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-managed-v7",
                expected_revision=1,
                source_revision=source_revision,
                reason="launch",
            )
            (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
            result_path = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / result_path, _fresh_result(root, state_path, attempt=1))
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-managed-v7",
                expected_revision=2,
                source_revision=source_revision,
                result_path=result_path,
                reason="done",
            )
            state = load_state(state_path)
            self.assertEqual(state["tasks"][0]["status"], "VERIFYING")
            self.assertEqual(state["stateRevision"], 3)
