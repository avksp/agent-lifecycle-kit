from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow.checkpoint_gate import invoke_checkpoint_gate, normalize_context_checkpoint_policy


class CheckpointGateTests(unittest.TestCase):
    def test_policy_defaults_to_minimal_disabled_behavior(self) -> None:
        policy = normalize_context_checkpoint_policy(None)
        self.assertFalse(policy["enabled"])
        self.assertEqual(policy["maxCheckpointsPerRun"], 64)

    def test_required_capture_fails_before_commit_data_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "work/release/run.state.json"
            state_path.parent.mkdir(parents=True)
            state = _state()
            state["planDigest"] = "invalid"
            state["contextCheckpointPolicy"] = {
                "enabled": True,
                "required": True,
                "milestoneEvents": ["task-completed"],
                "checkpointRoot": ".alk/context/checkpoints",
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with self.assertRaises(LifecycleError):
                invoke_checkpoint_gate(
                    state_path=state_path,
                    state=state,
                    operation_id="op-1",
                    event_type="task-completed",
                    payload={"result": "not enough lineage"},
                )
            self.assertFalse((root / ".alk/context/checkpoints").exists())
            self.assertEqual(state["stateRevision"], 1)

    def test_checkpoint_stays_with_its_project_under_a_shared_work_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve() / "work"
            for name, marker in (
                ("primary", "dir"),
                ("nested/work", "dir"),
                ("linked", "file"),
                ("standalone", None),
                ("tmp/standalone", None),
            ):
                with self.subTest(name=name):
                    project = work / name
                    project.mkdir(parents=True)
                    if marker == "dir":
                        (project / ".git").mkdir()
                    elif marker == "file":
                        (project / ".git").write_text("gitdir: unused", encoding="utf-8")
                    self._capture(project / ("run.state.json" if marker else "state.json"), project)
            self.assertFalse((work.parent / ".alk").exists())

    def test_conventional_checkpoint_layouts_keep_the_same_project_root(self) -> None:
        for layout in ("work", "work/example", "work/example/workflow"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / layout).mkdir(parents=True)
                self._capture(root / layout / "run.state.json", root)

    def test_custom_state_name_respects_explicit_project_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "work/run").mkdir(parents=True)
            with contextlib.chdir(root):
                self._capture(root / "work/run/state.json", root, package_root="../..")

    def _capture(self, path: Path, project: Path, *, package_root: str = ".") -> None:
        state = _state()
        state["packageRoot"] = package_root
        state["contextCheckpointPolicy"] = dict(enabled=True, required=True, milestoneEvents=["task-completed"])
        path.write_text(json.dumps(state), encoding="utf-8")
        receipt = invoke_checkpoint_gate(
            state_path=path,
            state=state,
            operation_id="op-1",
            event_type="task-completed",
            payload={"result": "complete"},
        )
        checkpoint = Path(receipt["checkpointPath"])
        self.assertEqual(checkpoint.parent, project / ".alk/context/checkpoints")
        self.assertTrue(checkpoint.is_file())

    def test_optional_capture_is_non_blocking_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "work/release/run.state.json"
            state_path.parent.mkdir(parents=True)
            state = _state()
            state["contextCheckpointPolicy"] = {
                "enabled": True,
                "required": False,
                "milestoneEvents": ["task-completed"],
                "checkpointRoot": ".alk/context/checkpoints",
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")
            first = invoke_checkpoint_gate(
                state_path=state_path,
                state=state,
                operation_id="op-1",
                event_type="task-completed",
                payload={"result": "complete"},
            )
            second = invoke_checkpoint_gate(
                state_path=state_path,
                state=state,
                operation_id="op-1",
                event_type="task-completed",
                payload={"result": "complete"},
            )
            self.assertEqual(first["status"], "PASS")
            self.assertEqual(first["checkpointDigest"], second["checkpointDigest"])
            self.assertEqual(len(list((root / ".alk/context/checkpoints").glob("*.json"))), 1)


def _state() -> dict:
    return {
        "schemaVersion": "agent-workflow-state.v3",
        "runId": "run-1",
        "packageId": "package-1",
        "planRevision": 1,
        "planDigest": "a" * 64,
        "sourceRevision": "main@abc",
        "stateRevision": 1,
        "phase": "RUNNING",
        "tasks": [],
    }


if __name__ == "__main__":
    unittest.main()
