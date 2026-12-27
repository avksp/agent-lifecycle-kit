"""Protect ordinary workflow appends without changing historical replay."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow import block_run, resolve_blocker
from agent_lifecycle.workflow.events import read_events
from agent_lifecycle.workflow.operation_kernel import commit_state, load_for_update

from .helpers import _write_state


def _pause(path: Path) -> None:
    block_run(path, operation_id="pause", expected_revision=1, blocker_code="manual", reason="hold")


def _resume(path: Path) -> None:
    resolve_blocker(path, operation_id="resume", expected_revision=2, reason="continue")


class JournalTerminationTests(unittest.TestCase):
    def test_initial_and_terminated_journals_remain_appendable(self) -> None:
        for initial in (None, b"", b" \n"):
            for ending in (b"\n", b"\r\n"):
                with self.subTest(initial=initial, ending=ending), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    path = _write_state(root, phase="RUNNING")
                    log = root / "events.jsonl"
                    if initial is not None:
                        log.write_bytes(initial)
                    _pause(path)
                    prefix = log.read_bytes().rstrip(b"\r\n") + ending
                    log.write_bytes(prefix)
                    _resume(path)
                    self.assertTrue(log.read_bytes().startswith(prefix))
                    self.assertEqual([e["stateRevision"] for e in read_events(log)], [2, 3])

    def test_unterminated_tail_blocks_update_and_commit_before_side_effects(self) -> None:
        for tail in (b"", b"\r", b"\n  ", b"\n{"):
            with self.subTest(tail=tail), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = _write_state(root, phase="RUNNING")
                _pause(path)
                log = root / "events.jsonl"
                prepared = load_for_update(path, operation_id="resume", expected_revision=2)
                log.write_bytes(log.read_bytes().removesuffix(b"\n") + tail)
                before = {f: f.read_bytes() for f in root.rglob("*") if f.is_file()}
                if tail != b"\n{":
                    self.assertEqual([e["operationId"] for e in read_events(log)], ["pause"])
                with self.assertRaises(LifecycleError) as load:
                    load_for_update(path, operation_id="resume", expected_revision=2)
                self.assertEqual(load.exception.code, "invalid-workflow-event-log")
                with self.assertRaises(LifecycleError) as update:
                    _resume(path)
                self.assertEqual(update.exception.code, "invalid-workflow-event-log")
                persist = Mock()
                with (
                    patch("agent_lifecycle.workflow.operation_kernel._prepare_mutation") as prepare,
                    self.assertRaises(LifecycleError) as commit,
                ):
                    commit_state(
                        path,
                        prepared,
                        operation_id="resume",
                        event_type="run-resolved",
                        payload={},
                        persist_artifacts=(persist,),
                    )
                self.assertEqual(commit.exception.code, "invalid-workflow-event-log")
                prepare.assert_not_called()
                persist.assert_not_called()
                self.assertEqual(before, {f: f.read_bytes() for f in root.rglob("*") if f.is_file()})
