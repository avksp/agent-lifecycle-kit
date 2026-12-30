"""A declared legacy task product must be observable without staging it."""

import subprocess
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path

from agent_lifecycle.changesets.snapshot import require_visible_writes
from agent_lifecycle.contracts import LifecycleError
from tests.workflow.test_plan_ownership import _prepare


class WriteVisibilityTests(unittest.TestCase):
    def test_legacy_ignore_rules_refuse_before_charging_an_attempt(self) -> None:
        for version in (4, 5):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp, chdir(tmp):
                self.check_refusal(version)

    def check_refusal(self, version: int) -> None:
        root = Path.cwd()
        outputs = [f"work/личные файлы/result-{i}.json" for i in range(4)]
        before = {}

        def exclude(state: Path) -> None:
            info = root / ".git/info"
            info.mkdir(exist_ok=True)
            (info / "exclude").write_bytes("/work/личные файлы/\n/src/file0.py\n".encode())
            before.update({p: p.read_bytes() for p in (state, root / "events.jsonl", root / ".git/index")})

        with self.assertRaises(LifecycleError) as error:
            _prepare(
                root,
                False,
                visible_state=version,
                restrictions={"writes": [*outputs, "src/file0.py"]},
                before_start=exclude,
            )
        self.assertTrue(before)
        self.assertEqual(error.exception.code, "task-write-not-observable")
        self.assertEqual(error.exception.details["paths"], outputs)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertFalse((root / "work/личные файлы").exists())

    def test_mixed_batches_include_last_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / ".gitignore").write_bytes(b"/z/hidden/\n")
            paths = [f"docs/example-{i:03d}.md" for i in range(100)]
            require_visible_writes(root, paths)
            with self.assertRaises(LifecycleError) as error:
                require_visible_writes(root, [*paths, "z/hidden/only.txt"])
            self.assertEqual(error.exception.code, "task-write-not-observable")
            self.assertEqual(error.exception.details["paths"], ["z/hidden/only.txt"])

    def test_dense_ignored_batch_reports_only_bounded_declared_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / ".gitignore").write_bytes(b"/private/\n")
            paths = [f"private/{i:03d}-{'x' * 100}" for i in range(128)]
            with self.assertRaises(LifecycleError) as error:
                require_visible_writes(root, paths)
            self.assertEqual(error.exception.code, "task-write-not-observable")
            blocked = error.exception.details["paths"]
            self.assertTrue(blocked)
            self.assertEqual(blocked, paths[: len(blocked)])
            self.assertLessEqual(sum(len(path.encode()) + 1 for path in blocked), 1024)

    def test_git_failure_is_not_a_visible_path(self) -> None:
        from unittest.mock import patch

        with (
            patch("agent_lifecycle.changesets.snapshot.BoundedProcess", side_effect=OSError),
            self.assertRaises(LifecycleError) as error,
        ):
            require_visible_writes(Path.cwd(), ["output.txt"])
        self.assertEqual(error.exception.code, "task-write-visibility-unavailable")

    def test_unindexed_context_still_requires_git_visibility(self) -> None:
        from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V4
        from agent_lifecycle.workflow.plan_ownership import check_protected_intake

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = {
                "schemaVersion": WORKFLOW_STATE_V4,
                "sourceRevision": "source",
                "packetSet": dict.fromkeys(("manifestDigest", "packetSetHash", "planLockSha256"), "a" * 64),
            }
            with self.assertRaises(LifecycleError) as error:
                check_protected_intake(root, state, {"writes": ["result.txt"]}, 1, state_path=root / "state.json")
            self.assertEqual(error.exception.code, "task-write-visibility-unavailable")
