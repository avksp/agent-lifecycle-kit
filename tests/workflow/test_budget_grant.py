import contextlib
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object, write_json_create
from agent_lifecycle.workflow import renew_execution_authorization
from agent_lifecycle.workflow.authorization import _validate_authorization_history, verify_current_execution_grant
from agent_lifecycle.workflow.events import event_log_path, read_events
from agent_lifecycle.workflow.state import load_state
from tests.contracts.test_operator_signature import envelope
from tests.workflow.helpers import _write_canonical_fixture
from tests.workflow.test_authorization_renewal import renewal
from tests.workflow.test_operator_signature_gates import invoke, native_fixture


class BudgetGrantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.chdir(self.root))

    def test_initial_signed_grant_requires_consistent_evidence(self) -> None:
        path, name = native_fixture(self.root, "authorize")
        invoke(path, "authorize", name)
        state = load_state(path)
        events = list(read_events(event_log_path(path, state)))
        grant = state["authorization"]
        verify = verify_current_execution_grant
        self.assertEqual(verify(self.root, state, events, failure_code="test-grant"), grant["authorizationReceipt"])
        for change in (
            {"schemaVersion": "agent-workflow-state.v3"},
            {"operationLedger": {}},
            {"authorization": {**grant, "revoked": True}},
            {"authorization": {**grant, "expiresAt": "2025-01-01T00:00:00Z"}},
        ):
            with self.subTest(field=next(iter(change))), self.assertRaises(LifecycleError):
                verify(self.root, {**state, **change}, events, failure_code="test-grant")
        unsigned = {k: v for k, v in state.items() if k not in {"operatorSignaturePolicy", "operatorSignatureAuthority"}}
        with self.assertRaises(LifecycleError):
            verify(self.root, unsigned, events, failure_code="test-grant")
        for sequence in ([], events + events):
            with self.subTest(length=len(sequence)), self.assertRaises(LifecycleError):
                verify(self.root, state, sequence, failure_code="test-grant")
        signature = self.root / (name + ".operator-signature.json")
        signature.write_bytes(b"{}")
        with self.assertRaises(LifecycleError):
            verify(self.root, state, events, failure_code="test-grant")

    def test_renewed_grant_requires_the_recorded_authorization_and_predecessor_ids(self) -> None:
        path, name = native_fixture(self.root, "authorize")
        state = load_state(path)
        now = datetime.now(UTC)
        initial = read_json_object(self.root / name)
        self._set_grant_times(initial, now - timedelta(minutes=5), now + timedelta(hours=1))
        _write_canonical_fixture(self.root / name, initial)
        _write_canonical_fixture(self.root / (name + ".operator-signature.json"),
                                 envelope(state, "authorize", operation_id="operation", subject=initial))
        invoke(path, "authorize", name)
        state = load_state(path)
        state["phase"] = "FINAL_AUDIT"
        _write_canonical_fixture(path, state)
        subject = renewal(state)
        self._set_grant_times(subject, now - timedelta(minutes=1), now + timedelta(hours=2))
        write_json_create(self.root / "renewal.json", subject)
        write_json_create(self.root / "renewal.json.operator-signature.json",
                          envelope(state, "authorize", operation_id="renew", subject=subject))
        renew_execution_authorization(path, operation_id="renew", expected_revision=state["stateRevision"],
                                      source_revision=state["sourceRevision"], receipt_path="renewal.json", reason="test renewal")
        state = load_state(path)
        journal = event_log_path(path, state)
        before = path.read_bytes(), journal.read_bytes()
        events = {event["operationId"]: event for event in read_events(journal)}
        self.assertEqual(verify_current_execution_grant(self.root, state, events.values(), failure_code="test-grant"),
                         state["authorization"]["authorizationReceipt"])
        initial_event = events["operation"]
        missing_initial_id = {**initial_event, "payload": {
            key: value for key, value in initial_event["payload"].items() if key != "authorizationId"
        }}
        with self.assertRaises(LifecycleError) as missing:
            verify_current_execution_grant(self.root, state, {**events, "operation": missing_initial_id}.values(),
                                           failure_code="test-grant")
        self.assertEqual(missing.exception.code, "invalid-workflow-event-log")
        legacy = {**events, "operation": missing_initial_id}.values()
        _, last, _ = _validate_authorization_history(self.root, state, legacy)
        self.assertEqual(last, events["renew"])
        renewed = events["renew"]
        previous = {**renewed["payload"]["previousAuthorization"], "authorizationReceipt": {}}
        broken = {**renewed, "payload": {**renewed["payload"], "previousAuthorization": previous}}
        with self.assertRaises(LifecycleError):
            verify_current_execution_grant(self.root, state, {**events, "renew": broken}.values(),
                                           failure_code="test-grant")
        for field in ("authorizationId", "previousAuthorizationId", "previousAuthorizationReceipt"):
            changed = {**renewed, "payload": {**renewed["payload"], field: "different-grant"}}
            with self.subTest(field=field), self.assertRaises(LifecycleError) as invalid:
                verify_current_execution_grant(self.root, state, {**events, "renew": changed}.values(), failure_code="test-grant")
            self.assertEqual(invalid.exception.code, "invalid-workflow-event-log")
        self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))

    @staticmethod
    def _set_grant_times(receipt: dict, issued: datetime, expires: datetime) -> None:
        receipt.update(issuedAt=issued.isoformat(), expiresAt=expires.isoformat())
        receipt["receiptDigest"] = canonical_digest({key: value for key, value in receipt.items() if key != "receiptDigest"})
