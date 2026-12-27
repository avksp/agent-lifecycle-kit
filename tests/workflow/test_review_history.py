"""A v7 technical interruption must match its recorded native history."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, write_json_create
from agent_lifecycle.workflow import (
    block_run,
    commit_task_result,
    operation_kernel,
    resolve_blocker,
    run_transitions,
    start_task,
)
from agent_lifecycle.workflow.continuation import _project_review_interruption
from agent_lifecycle.workflow.state import load_state, write_state_replace

from .helpers import _result, _write_state


def _pending_review(root: Path) -> Path:
    path = _write_state(root, phase="RUNNING", schema_version="agent-workflow-state.v7")
    state = load_state(path)
    now = datetime.now(UTC)
    state["budgets"]["maxTaskWallSeconds"] = 300
    state["runDeadlineAt"] = (now + timedelta(minutes=10)).isoformat()
    state["authorization"]["expiresAt"] = (now + timedelta(minutes=15)).isoformat()
    write_state_replace(path, state)
    start_task(
        path, task_id="WS-01", operation_id="start", expected_revision=1, source_revision="source", reason="start"
    )
    result = "work/WS-01/attempt-1/task-result.json"
    write_json_create(root / result, _result(attempt=1))
    commit_task_result(
        path,
        task_id="WS-01",
        operation_id="result",
        expected_revision=2,
        source_revision="source",
        result_path=result,
        reason="result",
    )
    return path


def _interrupted(root: Path, code: str = "review-response-missing") -> Path:
    path = _pending_review(root)
    block_run(
        path,
        operation_id="pause",
        expected_revision=3,
        blocker_code=code,
        review_task_id="WS-01",
        reason="interrupted",
    )
    return path


def _resolve(path: Path) -> None:
    resolve_blocker(path, operation_id="recover", expected_revision=4, reason="review again")


class ReviewHistoryTests(unittest.TestCase):
    def test_exact_interruption_resumes_verifying_without_acceptance(self) -> None:
        for code in ("review-response-missing", "review-response-truncated"):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                path = _interrupted(Path(tmp), code)
                before = load_state(path)
                _resolve(path)
                after = load_state(path)
                self.assertEqual(after["stateRevision"], 5)
                self.assertEqual(after["phase"], "RUNNING")
                self.assertEqual(after["tasks"], before["tasks"])
                self.assertEqual(after["tasks"][0]["status"], "VERIFYING")
                for key in ("runStartedAt", "runDeadlineAt", "authorization", "budgets"):
                    self.assertEqual(after[key], before[key])

    def test_legacy_start_without_clock_pair_still_resumes_the_recorded_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _interrupted(root)
            journal = root / "events.jsonl"
            lines = journal.read_bytes().splitlines(keepends=True)
            start = json.loads(lines[0])
            del start["payload"]["attemptClocks"]
            journal.write_bytes(canonical_bytes(start) + b"\n" + b"".join(lines[1:]))
            before = load_state(path)
            _resolve(path)
            after = load_state(path)
            self.assertEqual(after["phase"], "RUNNING")
            self.assertEqual(after["tasks"], before["tasks"])

    def test_incomplete_or_different_history_cannot_resume(self) -> None:
        changes = {
            "attempt-clocks": ("attemptClocks", None),
            "start-plan": ("planDigest", "a" * 64),
            "start-source": ("sourceRevision", "other"),
            "start-attempt": ("attempt", True),
            "result-attempt": ("attempt", True),
            "result-identity": ("result", {}),
        }
        for case in (
            "missing",
            "prefix",
            "prefix-id",
            "resolved",
            "bad-ledger",
            "removed-pair",
            "unterminated",
            "short",
            "gap",
            "subject",
            "operation",
            "foreign",
            "phase",
            *changes,
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = _interrupted(root)
                journal = root / "events.jsonl"
                lines = journal.read_bytes().splitlines(keepends=True)
                if case == "missing":
                    journal.unlink()
                elif case in ("prefix", "prefix-id"):
                    entry = {"stateRevision": 1}
                    if case == "prefix-id":
                        entry["operationId"] = "untracked"
                    journal.write_bytes(canonical_bytes(entry) + b"\n" + journal.read_bytes())
                elif case in changes:
                    index = 1 if case.startswith("result-") else 0
                    event = json.loads(lines[index])
                    key, value = changes[case]
                    event["payload"][key] = value
                    lines[index] = canonical_bytes(event) + b"\n"
                    journal.write_bytes(b"".join(lines))
                elif case == "resolved":
                    stale = load_state(path)["blocker"]
                    _resolve(path)
                    state = load_state(path)
                    state.update(phase="BLOCKED", blocker=stale)
                    write_state_replace(path, state)
                elif case in ("bad-ledger", "removed-pair"):
                    state = load_state(path)
                    if case == "bad-ledger":
                        del state["operationLedger"]["pause"]["recordedAt"]
                    else:
                        del state["operationLedger"]["result"]
                        journal.write_bytes(lines[0] + lines[-1])
                    write_state_replace(path, state)
                elif case == "unterminated":
                    journal.write_bytes(journal.read_bytes().removesuffix(b"\n"))
                elif case == "short":
                    journal.write_bytes(b"".join(lines[:-1]))
                elif case == "gap":
                    journal.write_bytes(lines[0] + lines[-1])
                else:
                    event = json.loads(lines[-1])
                    if case == "subject":
                        event["payload"]["blocker"]["reviewSubject"]["attempt"] = True
                    elif case == "operation":
                        event["operationId"] = "another"
                    elif case == "foreign":
                        event["runId"] = "another"
                    else:
                        event["payload"]["previousPhase"] = "READY"
                    journal.write_bytes(b"".join(lines[:-1]) + canonical_bytes(event) + b"\n")
                before = {f: f.read_bytes() for f in root.rglob("*") if f.is_file()}
                expected = "task-snapshot-journal-mismatch"
                if case in changes or case in ("phase", "subject", "removed-pair", "resolved"):
                    expected = "review-recovery-history-mismatch"
                if case == "unterminated":
                    expected = "invalid-workflow-event-log"
                state = load_state(path)
                identity = {
                    "phase": "BLOCKED",
                    "stateRevision": state["stateRevision"],
                    "sha256": canonical_digest(state),
                }
                projected = _project_review_interruption(
                    path, {"status": "PASS", "state": identity, "plan": {}}, "second", selected_task_id=None
                )
                self.assertIs(projected["reviewRecoveryEligible"], False)
                self.assertFalse(projected["stateWritten"])
                self.assertEqual(projected["blockers"][-1]["code"], expected)
                with self.assertRaises(LifecycleError) as error:
                    resolve_blocker(
                        path, operation_id="second", expected_revision=state["stateRevision"], reason="retry"
                    )
                self.assertEqual(error.exception.code, expected)
                self.assertEqual(before, {f: f.read_bytes() for f in root.rglob("*") if f.is_file()})

    def test_journal_replacement_before_commit_or_append_is_refused(self) -> None:
        for module, name in ((run_transitions, "commit_state"), (operation_kernel, "append_event")):
            with self.subTest(boundary=name):
                self._assert_replacement_refused(module, name)

    def _assert_replacement_refused(self, module, name: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _interrupted(root)
            journal = root / "events.jsonl"
            original = journal.read_bytes()
            state = path.read_bytes()
            publish = getattr(module, name)

            def replace_then_publish(**kwargs):
                replacement = root / "replacement"
                replacement.write_bytes(original)
                replacement.replace(journal)
                return publish(**kwargs)

            with patch.object(module, name, replace_then_publish), self.assertRaises(LifecycleError) as error:
                _resolve(path)
            self.assertEqual(error.exception.code, "authority-input-changed")
            self.assertEqual(path.read_bytes(), state)
            self.assertEqual(journal.read_bytes(), original)
