from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object, write_json_create  # noqa: E402
from agent_lifecycle.workflow import authorize_execution, start_execution, status  # noqa: E402
from agent_lifecycle.workflow.events import event_log_path, prepare_event, read_events  # noqa: E402
from agent_lifecycle.workflow.state import load_state, record_operation  # noqa: E402


class WorkflowAuthorizationTests(unittest.TestCase):
    def test_journal_keeps_microsecond_precision_on_exact_second(self) -> None:
        class ApplyClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2099, 8, 24, tzinfo=UTC).astimezone(tz)

        state = {"stateRevision": 2, "operationLedger": {}}
        with patch("agent_lifecycle.workflow.state.datetime", ApplyClock):
            record_operation(state, operation_id="grant", event_type="execution-authorized")
            event = prepare_event(state=state, operation_id="grant", event_type="execution-authorized", payload={})
        self.assertEqual(event["recordedAt"], "2099-08-24T00:00:00.000000Z")
        self.assertEqual(event["recordedAt"], state["operationLedger"]["grant"]["recordedAt"])

    def test_same_second_authorization_preserves_journal_chronology(self) -> None:
        class ApplyClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2099, 8, 24, 0, 0, 0, 900000, tzinfo=UTC).astimezone(tz)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root)
            state = load_state(state_path)
            receipt_path = root / "authorization.json"
            write_json_create(receipt_path, _receipt(state, issued_at="2099-08-24T00:00:00.500000Z"))
            receipt_bytes = receipt_path.read_bytes()
            journal_path = event_log_path(state_path, state)
            whole_second = "2099-08-24T00:00:00Z"
            legacy_event = prepare_event(
                state=state,
                operation_id="legacy-op",
                event_type="workflow-state-migrated",
                payload={},
                recorded_at=whole_second,
            )
            write_json_create(journal_path, legacy_event)
            legacy_bytes = journal_path.read_bytes()

            with (
                patch("agent_lifecycle.contracts.workflow_authorization_schemas.datetime", ApplyClock),
                patch("agent_lifecycle.workflow.state.datetime", ApplyClock),
            ):
                authorize_execution(
                    state_path,
                    operation_id="authorize-op",
                    expected_revision=1,
                    source_revision="source",
                    receipt_path=receipt_path.name,
                    reason="operator approved execution",
                )

            journal_bytes = journal_path.read_bytes()
            previous, authorized = read_events(journal_path)
            receipt = read_json_object(receipt_path, label="authorization receipt")
            stored = load_state(state_path)
            self.assertEqual(stored["phase"], "READY")
            self.assertEqual((stored["updatedAt"], stored["authorization"]["grantedAt"]), (whole_second, whole_second))
            self.assertEqual(previous["recordedAt"], whole_second)
            self.assertEqual(authorized["eventType"], "execution-authorized")
            self.assertEqual(authorized["recordedAt"], stored["operationLedger"]["authorize-op"]["recordedAt"])
            recorded = datetime.fromisoformat(authorized["recordedAt"])
            self.assertGreater(recorded, datetime.fromisoformat(receipt["issuedAt"]))
            self.assertEqual(authorized["recordedAt"], "2099-08-24T00:00:00.900000Z")
            self.assertTrue(journal_bytes.startswith(legacy_bytes))
            self.assertEqual(receipt_path.read_bytes(), receipt_bytes)
            self.assertEqual(journal_path.read_bytes(), journal_bytes)

    def test_authorize_consumes_receipt_once_and_moves_to_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            write_json_create(root / "authorization.json", _receipt(state))

            payload = authorize_execution(
                state_path,
                operation_id="authorize-op",
                expected_revision=1,
                source_revision="source",
                receipt_path="authorization.json",
                reason="operator approved execution",
            )
            self.assertEqual(payload["phase"], "READY")
            self.assertTrue(payload["authorization"]["granted"])

            with self.assertRaises(LifecycleError) as raised:
                authorize_execution(
                    state_path,
                    operation_id="authorize-replay",
                    expected_revision=2,
                    source_revision="source",
                    receipt_path="authorization.json",
                    reason="replay",
                )
            self.assertEqual(raised.exception.code, "invalid-phase")

    def test_plan_only_cannot_start_or_request_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="PLAN_ONLY", start_mode="plan-only", granted=False, required=False)
            self.assertEqual(status(state_path)["nextAction"]["type"], "none")
            with self.assertRaises(LifecycleError) as raised:
                start_execution(
                    state_path,
                    operation_id="plan-only-start",
                    expected_revision=1,
                    source_revision="source",
                    reason="must remain planning-only",
                )
            self.assertEqual(raised.exception.code, "plan-only-not-executable")


def _write_state(
    root: Path,
    *,
    phase: str = "AWAITING_AUTHORIZATION",
    start_mode: str = "approval-required",
    granted: bool = False,
    required: bool = True,
) -> Path:
    state = {
        "schemaVersion": "agent-workflow-state.v4",
        "runId": "run",
        "packageId": "package",
        "planRevision": 3,
        "planDigest": "a" * 64,
        "sourceRevision": "source",
        "stateRevision": 1,
        "phase": phase,
        "runStartedAt": "2026-08-24T00:00:00Z",
        "packageRoot": ".",
        "eventLog": "events.jsonl",
        "operationLedger": {},
        "authorization": {"required": required, "granted": granted},
        "startMode": start_mode,
        "budgets": {},
        "tasks": [],
        "blocker": None,
    }
    path = root / "run.state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def _receipt(state: dict, *, issued_at: str = "2099-08-23T23:59:00Z") -> dict:
    body = {
        "schemaVersion": "agent-workflow-authorization-receipt.v1",
        "status": "PASS",
        "decision": "ALLOW",
        "authorizationId": "auth-1",
        "runId": state["runId"],
        "packageId": state["packageId"],
        "planRevision": state["planRevision"],
        "planDigest": state["planDigest"],
        "sourceRevision": state["sourceRevision"],
        "stateRevision": state["stateRevision"],
        "authorizedBy": "release-lead",
        "issuedAt": issued_at,
        "expiresAt": "2099-08-24T00:30:00Z",
    }
    return {**body, "receiptDigest": canonical_digest(body)}


if __name__ == "__main__":
    unittest.main()
