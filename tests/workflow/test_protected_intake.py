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
