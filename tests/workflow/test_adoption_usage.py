"""Cumulative costs belong to the task across plan revisions in one run."""

import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import write_json_create
from agent_lifecycle.contracts.workflow_state_authority import historical_snapshots
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3
from agent_lifecycle.workflow import adopt_plan, start_execution, start_task
from agent_lifecycle.workflow.artifacts import artifact_identity
from agent_lifecycle.workflow.initialization import migrate_workflow_state
from agent_lifecycle.workflow.state import load_state
from tests.workflow.helpers import _write_state
from tests.workflow.test_plan_adoption import _write_authority_bundle


class AdoptionUsageTests(unittest.TestCase):
    def test_readoption_retains_costs_without_reusing_the_prior_attempt(self):
        for version in (4, 5):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                self._readopt(Path(tmp).resolve(), version)

    def _readopt(self, root, version):
        path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V3)
        state = json.loads(path.read_bytes())
        task = state["tasks"][0]
        old_path = "work/WS-01/attempt-1/task-result.json"
        result = {"taskId": task["id"], "attempt": 1}
        write_json_create(root / old_path, result)
        totals = {"reportedTokens": 1234, "iterations": 1, "toolCalls": 2, "actualUsd": None}
        task.update(
            status="VERIFYING",
            attempt=1,
            result=artifact_identity(root, old_path, result),
            usageTotals=totals,
            usageIterations=[{"reportedTokens": 1234}],
        )
        path.write_text(json.dumps(state), encoding="utf-8")

        def operation(name):
            return dict(
                operation_id=name, expected_revision=load_state(path)["stateRevision"], source_revision="source"
            )

        migrate_workflow_state(path, **operation("native"))
        if version == 5:
            migrate_workflow_state(path, target_schema="agent-workflow-state.v5", **operation("storage"))
        manifest = _write_authority_bundle(
            root,
            task_fields={
                "artifactPaths": {
                    role: f"work/r2/WS-01/attempt-{{attempt}}/task-{role}.json" for role in ("result", "review")
                }
            },
        )
        adopt_plan(
            path,
            manifest_path=manifest,
            reset_tasks=True,
            start_mode="auto-after-freeze",
            authorized_by="test",
            **operation("adopt"),
        )
        adopted = load_state(path)
        self.assertEqual(adopted["schemaVersion"], f"agent-workflow-state.v{version}")
        prior = list(historical_snapshots(adopted, root=root))[-1]["tasks"][0]
        self.assertEqual(prior["usageTotals"], totals)
        self.assertEqual(prior["usageIterations"], task["usageIterations"])
        current = adopted["tasks"][0]
        self.assertEqual(current["usageTotals"], totals)
        self.assertEqual(current["usageIterations"], [])
        self.assertEqual(current["attempt"], 0)
        self.assertNotIn("result", current)
        start_execution(path, reason="new plan", **operation("run"))
        start_task(path, task_id="WS-01", reason="new attempt", **operation("task"))
        active = load_state(path)["tasks"][0]
        self.assertEqual(active["usageTotals"], totals)
        self.assertEqual(active["attempt"], 1)
        self.assertEqual(json.loads((root / old_path).read_bytes()), result)

    def test_prior_totals_do_not_become_zero_or_leak_into_other_tasks(self):
        from agent_lifecycle.workflow.plan_adoption import _inherit_plan_incompatibilities

        prior = [
            {"id": "missing", "attempt": 1},
            {"id": "null", "attempt": 1, "usageTotals": None},
            {"id": "partial", "attempt": 1, "usageTotals": {"reportedTokens": 44, "unknownHolds": ["review"]}},
            {"id": "unstarted", "attempt": 0, "usageTotals": {"reportedTokens": 0}},
        ]
        tasks = [
            {"id": key, "usageTotals": {"reportedTokens": 0}}
            for key in ("new", "partial", "unstarted", "missing", "null")
        ]
        _inherit_plan_incompatibilities({"tasks": prior}, tasks)
        by_id = {task["id"]: task for task in tasks}
        self.assertNotIn("usageTotals", by_id["missing"])
        self.assertIsNone(by_id["null"]["usageTotals"])
        self.assertEqual(by_id["partial"]["usageTotals"], prior[2]["usageTotals"])
        self.assertIsNot(by_id["partial"]["usageTotals"]["unknownHolds"], prior[2]["usageTotals"]["unknownHolds"])
        for key in ("new", "unstarted"):
            self.assertEqual(by_id[key]["usageTotals"], {"reportedTokens": 0})

        next_tasks = [{"id": "missing", "usageTotals": {"reportedTokens": 0}}]
        _inherit_plan_incompatibilities({"tasks": tasks}, next_tasks)
        self.assertNotIn("usageTotals", next_tasks[0])
