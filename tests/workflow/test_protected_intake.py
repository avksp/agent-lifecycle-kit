"""Admission and result checks for protected changes in a managed Git workspace."""

import contextlib
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, write_json_create
from agent_lifecycle.workflow import commit_task_result
from tests.workflow.helpers import _fresh_result
from tests.workflow.test_plan_ownership import _prepare


class ProtectedIntakeTests(unittest.TestCase):
    def test_reject_before_recording_attempt(self):
        for version in (4, 5):
            for change in ("draft", "modified", "deleted", "link", "neighbor"):
                with (
                    self.subTest(version=version, change=change),
                    tempfile.TemporaryDirectory() as tmp,
                    contextlib.chdir(tmp),
                ):
                    self._check_protected_change(version, change)

    def _check_protected_change(self, version, change):
        root = Path.cwd()
        before = {}
        field = "readOnly" if change == "modified" else "forbiddenWrites"

        def change_tree(state):
            base = root / "drafts/base.md"
            if change == "draft":
                for i in range(5):
                    (base.parent / f"{i}.md").write_text("draft")
            elif change == "modified":
                base.write_text("updated")
            elif change == "neighbor":
                (base.parent / "other.md").write_text("new")
            else:
                base.unlink()
                if change == "link":
                    try:
                        base.symlink_to("../src/file0.py")
                    except OSError as exc:
                        self.skipTest(str(exc))
            before.update({p: p.read_bytes() for p in (state, root / "events.jsonl")})

        with self.assertRaises(LifecycleError) as caught:
            _prepare(
                root,
                False,
                visible_state=version,
                restrictions={field: ["drafts"]},
                before_start=change_tree,
            )
        self.assertTrue(before)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(caught.exception.code, "task-ownership-violation")
        self.assertIn("before task start", str(caught.exception))
        receipt = caught.exception.details["ownership"]
        self.assertEqual(receipt["attempt"], 1)
        expected = {"drafts/other.md" if change == "neighbor" else "drafts/base.md"}
        if change == "draft":
            expected = {f"drafts/{i}.md" for i in range(5)}
        self.assertEqual({b["path"] for b in receipt["blockers"]}, expected)

    def test_clean_start_still_checks_later_changes(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            state, _, _, _, task, _, common = _prepare(root, False, restrictions={"forbiddenWrites": ["drafts"]})
            (root / "drafts/new.md").write_text("new")
            result = _fresh_result(root, state, attempt=1)
            result["taskPacketHash"] = task["packet"]["sha256"]
            path = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / path, result)
            with self.assertRaises(LifecycleError) as caught:
                commit_task_result(state, task_id="WS-01", result_path=path, reason="fixture", **common("commit"))
            self.assertEqual(caught.exception.code, "task-ownership-violation")

    def test_indexed_start_refuses_unowned_paths_without_charging(self):
        folders = ("docs", "tools", "src", "tests")
        paths = {f"{folders[i % 4]}/prior-{i}.txt" for i in range(14)}
        for version in (4, 5):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                root = Path.cwd()
                before = {}

                def add_changes(state, root=root, before=before):
                    for name in paths:
                        path = root / name
                        path.parent.mkdir(exist_ok=True)
                        path.write_text("prior")
                    before.update({p: p.read_bytes() for p in (state, root / "events.jsonl")})

                with self.assertRaises(LifecycleError) as caught:
                    _prepare(root, False, visible_state=version, before_start=add_changes)
                self.assertEqual(caught.exception.code, "task-ownership-violation")
                receipt = caught.exception.details["ownership"]
                self.assertEqual(receipt["attempt"], 1)
                self.assertEqual(
                    {(b["category"], b["path"]) for b in receipt["blockers"]}, {("unowned", name) for name in paths}
                )
                self.assertEqual(len(before), 2)
                for path, data in before.items():
                    self.assertEqual(path.read_bytes(), data)

    def test_indexed_start_does_not_admit_packet_neighbor(self):
        name = "plans/package/workflow/task-packets/extra.json"
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            with self.assertRaises(LifecycleError) as caught:
                _prepare(root, False, visible_state=4, before_start=lambda _: (root / name).write_text("{}"))
            self.assertEqual(caught.exception.code, "task-ownership-violation")
            self.assertEqual([b["path"] for b in caught.exception.details["ownership"]["blockers"]], [name])

    def test_validated_gate_receipt_does_not_grant_ownership(self):
        from unittest.mock import patch

        name = "gates/G-PRE/WS-01/attempt-1/pre-launch-start.json"
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            before = {}

            def add_receipt(state):
                write_json_create(root / name, {"gateId": "G-PRE"})
                before.update({p: p.read_bytes() for p in (state, root / "events.jsonl")})

            with (
                patch(
                    "agent_lifecycle.workflow.task_start.validate_controller_gates", return_value=[{"path": name}]
                ) as validate,
                self.assertRaises(LifecycleError) as caught,
            ):
                _prepare(root, False, visible_state=4, before_start=add_receipt)
            validate.assert_called_once()
            self.assertEqual(caught.exception.code, "task-ownership-violation")
            self.assertEqual([b["path"] for b in caught.exception.details["ownership"]["blockers"]], [name])
            self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_ignored_protected_input_precedes_worker_attempt(self):
        import json

        from agent_lifecycle.workflow import start_task
        from agent_lifecycle.workflow.state import load_state
        from tests.workflow import test_linked_attempt
        from tests.workflow.helpers import _bind_managed_git_fixture, _write_canonical_fixture

        for linked, field in ((True, "forbiddenWrites"), (False, "readOnly")):
            with self.subTest(linked=linked, field=field):
                case = test_linked_attempt.LinkedAttemptTests()
                self.addCleanup(case.doCleanups)
                case._prepare()
                name = "work/private/draft"
                state = load_state(case.path)
                state["writePolicy"][field] = [name]
                manifest = json.loads((case.root / state["manifestPath"]).read_bytes())
                manifest.update(state["writePolicy"])
                manifest["workstreams"][0]["artifactPaths"] = state["tasks"][0]["artifactPaths"]
                _bind_managed_git_fixture(case.root, state, manifest)
                _write_canonical_fixture(case.path, state)
                path = (case.worker if linked else case.root) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("prior")
                before = case.path.read_bytes()
                journal = case.root / "events.jsonl"
                self.assertFalse(journal.exists())
                with self.assertRaises(LifecycleError) as caught:
                    start_task(
                        case.path,
                        **case.args,
                        expected_revision=1,
                        operation_id="start",
                        source_worktree=case.worker if linked else None,
                    )
                self.assertEqual(caught.exception.code, "task-ownership-violation")
                self.assertEqual([b["path"] for b in caught.exception.details["ownership"]["blockers"]], [name])
                self.assertEqual(case.path.read_bytes(), before)
                self.assertFalse(journal.exists())
