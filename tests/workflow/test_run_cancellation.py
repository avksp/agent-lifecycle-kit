"""Native cancellation, signed authority, and preservation of run history."""

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts import LifecycleError, canonical_digest, load_json_object
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3, WORKFLOW_STATE_V7
from agent_lifecycle.workflow import apply_budget_decision, block_run, cancel_run, migrate_workflow_state, start_task
from agent_lifecycle.workflow.events import read_events
from agent_lifecycle.workflow.state import load_state, require_current_authorization
from tests.cli.helpers import _run_cli
from tests.contracts.test_operator_signature import END, START, envelope, inventory, state
from tests.workflow.helpers import _pause_budget_overrun, _write_canonical_fixture, _write_state
from tests.workflow.test_closing_policy import _context
from tests.workflow.test_operator_signature_gates import write


def _cancel_args(path: Path, revision: int, reason: str = "Operator stopped the run") -> list[str]:
    return [
        "workflow",
        "cancel",
        "--state",
        str(path),
        "--operation-id",
        "cancel",
        "--expected-revision",
        str(revision),
        "--reason",
        reason,
    ]


def _sign_cancel(path: Path, selected: dict, operation: str, reason: str) -> str:
    subject = {
        "schemaVersion": "agent-workflow-cancellation.v1",
        "stateDigest": canonical_digest(selected),
        "reason": reason,
    }
    signature = path.parent / f"{operation}.operator-signature.json"
    write(signature, envelope(selected, "cancel", operation_id=operation, subject=subject))
    return signature.name


class WorkflowCancellationTests(unittest.TestCase):
    def test_cli_stops_a_blocked_run_after_authorization_expiry_and_keeps_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                path,
                task_id="WS-01",
                operation_id="start",
                expected_revision=1,
                source_revision="source",
                reason="Begin attempt",
            )
            block_run(path, operation_id="pause", expected_revision=2, blocker_code="operator-pause", reason="Wait")
            before = load_state(path)
            before["authorization"]["expiresAt"] = "2000-01-01T00:00:00Z"
            write(path, before)
            journal = root / "events.jsonl"
            prior_events = journal.read_bytes()

            signature = _sign_cancel(path, before, "cancel", "Operator stopped the run")
            code, result = _run_cli([*_cancel_args(path, 3), "--operator-signature", signature])

            self.assertEqual(code, 0, result)
            self.assertEqual(result["nextAction"]["type"], "none")
            current = load_state(path)
            self.assertEqual(current["phase"], "CANCELLED")
            self.assertEqual(current["stateRevision"], 4)
            self.assertIsNone(current["blocker"])
            allowed = {"phase", "stateRevision", "updatedAt", "blocker", "operationLedger"}
            self.assertEqual(
                {k: v for k, v in current.items() if k not in allowed},
                {k: v for k, v in before.items() if k not in allowed},
            )
            self.assertTrue(journal.read_bytes().startswith(prior_events))
            events = list(read_events(journal))
            self.assertEqual(len(events), 3)
            event = events[-1]
            self.assertEqual(event["eventType"], "run-cancelled")
            self.assertEqual(event["payload"]["previousBlocker"], before["blocker"])
            self.assertEqual(event["payload"]["stateDigest"], canonical_digest(before))
            self.assertEqual(event["payload"]["reason"], "Operator stopped the run")

            after = inventory(root)
            self.assertNotEqual(_run_cli(_cancel_args(path, 4))[0], 0)
            renewal = [
                "workflow",
                "authorization-renew",
                "--state",
                str(path),
                "--operation-id",
                "renew",
                "--expected-revision",
                "4",
                "--source-revision",
                "source",
                "--receipt",
                "absent.json",
                "--reason",
                "Resume",
            ]
            code, refusal = _run_cli(renewal)
            self.assertNotEqual(code, 0)
            self.assertEqual(refusal["code"], "terminal-run")
            with self.assertRaises(LifecycleError) as stopped:
                require_current_authorization(current)
            self.assertEqual(stopped.exception.code, "terminal-run")
            self.assertEqual(inventory(root), after)

    def test_required_signature_binds_the_cli_status_digest_and_exact_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "run.state.json"
            selected = state()
            write(path, selected)
            code, status = _run_cli(["workflow", "status", "--state", str(path)])
            self.assertEqual(code, 0, status)
            subject = {
                "schemaVersion": "agent-workflow-cancellation.v1",
                "stateDigest": status["identity"]["canonicalJson"]["sha256"],
                "reason": "Operator stopped the run",
            }
            signature = root / "cancel.operator-signature.json"
            signed = envelope(selected, "cancel", operation_id="cancel", subject=subject)
            subject_path = root / "cancel-subject.json"
            write(subject_path, subject)
            with patch("agent_lifecycle.cli.operator_signature_commands.Path.cwd", return_value=root.resolve()):
                code, request = _run_cli(
                    [
                        "operator-signature",
                        "request",
                        "--kind",
                        "cancel",
                        "--state",
                        path.name,
                        "--subject",
                        subject_path.name,
                        "--operation-id",
                        "cancel",
                        "--signer-fingerprint",
                        signed["payload"]["signerFingerprint"],
                        "--valid-from",
                        START,
                        "--expires-at",
                        END,
                    ]
                )
            self.assertEqual(code, 0, request)
            self.assertEqual(request["payload"], signed["payload"])
            write(signature, signed)
            before = inventory(root)
            for args, expected in (
                (_cancel_args(path, 1), "operator-signature-missing"),
                (
                    [*_cancel_args(path, 1, "Changed reason"), "--operator-signature", signature.name],
                    "operator-signature-invalid",
                ),
            ):
                code, result = _run_cli(args)
                self.assertNotEqual(code, 0)
                self.assertEqual(result["code"], expected)
                self.assertEqual(inventory(root), before)

            args = [*_cancel_args(path, 1), "--operator-signature", signature.name]
            write(path, {**selected, "budgets": {"maxParallelTasks": 2}})
            changed = inventory(root)
            code, result = _run_cli(args)
            self.assertNotEqual(code, 0)
            self.assertEqual(result["code"], "operator-signature-invalid")
            self.assertEqual(inventory(root), changed)
            write(path, selected)

            code, result = _run_cli(args)
            self.assertEqual(code, 0, result)
            current = load_state(path)
            self.assertEqual(current["phase"], "CANCELLED")
            self.assertEqual(current["authorization"], selected["authorization"])
            (event,) = read_events(root / "events.jsonl")
            self.assertTrue(event["payload"]["operatorSignature"]["signatureVerified"])

    def test_budget_wait_preserves_receipts_and_refuses_new_work_with_valid_grant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            _pause_budget_overrun(root, path)
            before = load_state(path)
            prior_receipts = inventory(root / "work")
            self.assertTrue(prior_receipts)
            self.assertTrue(before["authorization"]["granted"])
            signature = _sign_cancel(path, before, "cancel", "Operator stopped the run")
            code, result = _run_cli([*_cancel_args(path, 3), "--operator-signature", signature])
            self.assertEqual(code, 0, result)
            current = load_state(path)
            for field in ("tasks", "budgets", "authorization", "runStartedAt"):
                self.assertEqual(current[field], before[field])
            self.assertEqual(inventory(root / "work"), prior_receipts)

            after = inventory(root)
            with self.assertRaises(LifecycleError) as refused:
                start_task(
                    path,
                    task_id="WS-01",
                    operation_id="start-again",
                    expected_revision=4,
                    source_revision="source",
                    reason="Try to open work",
                )
            self.assertEqual(refused.exception.code, "terminal-run")
            self.assertEqual(inventory(root), after)

    def test_preexisting_budget_abort_can_migrate_without_reopening_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V3)
            _pause_budget_overrun(root, path)
            apply_budget_decision(
                path,
                task_id="WS-01",
                operation_id="abort",
                expected_revision=3,
                source_revision="source",
                decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
                action="abort",
                applied_receipt_path="work/WS-01/attempt-1/budget-decision-applied.json",
                operator_identity_hash="test-operator",
                reason="Budget exhausted",
            )
            before = load_state(path)
            original_receipts = inventory(root / "work")
            for revision, version in ((4, "v4"), (5, "v5")):
                migrate_workflow_state(
                    path,
                    operation_id=f"migrate-{version}",
                    expected_revision=revision,
                    source_revision="source",
                    target_schema=f"agent-workflow-state.{version}",
                )
                current = load_state(path)
                self.assertEqual(current["schemaVersion"], f"agent-workflow-state.{version}")
                for field in ("phase", "authorization", "budgets", "runStartedAt", "blocker"):
                    self.assertEqual(current[field], before[field])
                for field in ("status", "attempt", "attemptStartedAt", "attemptDeadlineAt"):
                    self.assertEqual(current["tasks"][0][field], before["tasks"][0][field])
            self.assertEqual(inventory(root / "work"), original_receipts)

    def test_cancel_requires_current_journal_after_initial_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                path,
                task_id="WS-01",
                operation_id="start",
                expected_revision=1,
                source_revision="source",
                reason="Begin attempt",
            )
            journal = root / "events.jsonl"
            prior = journal.read_bytes()
            block_run(path, operation_id="pause", expected_revision=2, blocker_code="operator-pause", reason="Wait")
            signature = _sign_cancel(path, load_state(path), "cancel", "Stop")
            for revision, contents in ((2, prior), (None, b""), (None, None)):
                with self.subTest(event_revision=revision, missing=contents is None):
                    if contents is None:
                        journal.unlink()
                    else:
                        journal.write_bytes(contents)
                    before = inventory(root)
                    with self.assertRaises(LifecycleError) as refused:
                        cancel_run(
                            path,
                            operation_id="cancel",
                            expected_revision=3,
                            reason="Stop",
                            signature_path=signature,
                        )
                    self.assertEqual(refused.exception.code, "workflow-split-brain")
                    self.assertEqual(refused.exception.details, {"stateRevision": 3, "eventRevision": revision})
                    self.assertEqual(inventory(root), before)

    def test_legacy_journal_operation_collision_refuses_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V3)
            start_task(
                path,
                task_id="WS-01",
                operation_id="cancel",
                expected_revision=1,
                source_revision="source",
                reason="Historical operation",
            )
            legacy = load_state(path)
            del legacy["operationLedger"]
            write(path, legacy)
            before = inventory(root)
            code, result = _run_cli(_cancel_args(path, 2))
            self.assertNotEqual(code, 0)
            self.assertEqual(result["code"], "duplicate-operation")
            self.assertEqual(inventory(root), before)

    def test_completed_and_closing_only_runs_keep_their_state(self) -> None:
        for phase, closing, expected in (
            ("COMPLETE", None, "terminal-run"),
            ("RUNNING", _context(), "closing-action-refused"),
        ):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = _write_state(root, phase=phase, schema_version=WORKFLOW_STATE_V7)
                if closing:
                    _write_canonical_fixture(path, {**load_state(path), "closingWindow": closing})
                before = inventory(root)
                with patch(
                    "agent_lifecycle.workflow.run_transitions.operator_observed_at",
                    return_value="2026-09-23T01:30:00.000000Z",
                ):
                    code, result = _run_cli(_cancel_args(path, 1))
                self.assertNotEqual(code, 0)
                self.assertEqual(result["code"], expected)
                self.assertEqual(inventory(root), before)

    def test_stale_blank_and_concurrent_operations_leave_one_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            before = path.read_bytes()
            for operation, revision, reason, expected in (
                ("cancel", 2, "Stopped", "state-revision-mismatch"),
                ("cancel", 1, " ", "invalid-run-cancellation"),
                (" ", 1, "Stopped", "invalid-run-cancellation"),
            ):
                with self.assertRaises(LifecycleError) as refused:
                    cancel_run(path, operation_id=operation, expected_revision=revision, reason=reason)
                self.assertEqual(refused.exception.code, expected)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse((root / "events.jsonl").exists())

            signatures = {
                op: _sign_cancel(path, load_json_object(before), op, "Stop") for op in ("first", "second")
            }

            def cancel(operation_id: str) -> str:
                try:
                    cancel_run(
                        path,
                        operation_id=operation_id,
                        expected_revision=1,
                        reason="Stop",
                        signature_path=signatures[operation_id],
                    )
                except LifecycleError as exc:
                    return exc.code
                return "cancelled"

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = set(pool.map(cancel, ("first", "second")))
            self.assertEqual(outcomes, {"cancelled", "state-revision-mismatch"})
            (event,) = read_events(root / "events.jsonl")
            self.assertEqual(event["payload"]["stateDigest"], canonical_digest(load_json_object(before)))
