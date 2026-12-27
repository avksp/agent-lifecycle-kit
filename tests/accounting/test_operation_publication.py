"""Publication metadata belongs to a specific committed result, never to the latest run by default."""

import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.accounting.contracts import canonical, digest
from agent_lifecycle.accounting.journal import Journal, JournalUnavailable
from agent_lifecycle.accounting.workflow_state_store import WorkflowStore
from agent_lifecycle.contracts.canonical import canonical_digest
from agent_lifecycle.contracts.workflow_state_schemas import COMMITTED_RESULT_V1, PROJECTION_STATUS_V1
from tests.accounting import test_workflow_store as fixture


class OperationPublicationTests(unittest.TestCase):
    def replay(self, *, status="ACK", projection=None, result=None, current=False, ack=None, generation=None):
        with tempfile.TemporaryDirectory() as tmp, Journal(Path(tmp) / "journal.db", fixture.WRITER) as journal:
            binding = fixture.WorkflowSchemaTests._binding(journal)
            state = dict(fixture.WorkflowSchemaTests._state(), stateRevision=3)
            store = WorkflowStore(journal, binding, canonical_digest(binding))
            revision = 3 if current else 2
            state_hash = digest(state) if current else "c" * 64
            proof = {"path": "proof.json", "sha256": "f" * 64, "bytes": 11}
            ref = {"path": "ack.json", "sha256": "e" * 64, "bytes": 10} if status == "ACK" else None
            shared = dict(
                runId="run", stateDigest=state_hash, eventBundleDigest="d" * 64, committedProofEnvelopeRef=proof
            )
            committed = dict(
                shared,
                schemaVersion=COMMITTED_RESULT_V1,
                operationId="op",
                requestDigest="b" * 64,
                beforeRevision=revision - 1,
                afterRevision=revision,
                projectionGeneration=7,
                semanticResultRef={"path": "result.json", "sha256": "a" * 64, "bytes": 20},
                closingWindowId=None,
                policyEventId=None,
                authorityDecisionRef=None,
                resourcePolicyEffectRef=None,
                deadlineDecisionRef=None,
                clockObservationRef=None,
            )
            committed.update(result or {})
            committed["resultDigest"] = canonical_digest(committed)
            payload = dict(
                shared,
                schemaVersion=PROJECTION_STATUS_V1,
                workflowRevision=revision,
                generation=7,
                status=status,
                ackRef=ref,
            )
            payload.update(projection or {})
            db = journal._db
            with journal._transaction():
                db.execute(
                    "INSERT INTO workflow_bindings VALUES(?,?,?)",
                    ("run", canonical_digest(binding), canonical(binding)),
                )
                db.execute(
                    "INSERT INTO workflow_states VALUES(?,?,?,?,?)",
                    (
                        "run",
                        3,
                        digest(state),
                        canonical(state),
                        generation if generation is not None else (7 if current else 9),
                    ),
                )
                db.execute(
                    "INSERT INTO workflow_transitions VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        "run",
                        "op",
                        "b" * 64,
                        revision - 1,
                        revision,
                        digest(committed),
                        canonical(committed),
                        None,
                        None,
                        None,
                    ),
                )
                db.execute(
                    "INSERT INTO workflow_projection_outbox VALUES(?,?,?,?,?,?,?)",
                    ("run", 7, state_hash, "d" * 64, canonical(payload), status, ack or (ref and ref["sha256"])),
                )
            before = db.total_changes
            try:
                replay = store.reconcile_operation("op", "b" * 64)
            finally:
                self.assertEqual(db.total_changes, before)
            self.assertEqual(replay["status"], "COMMITTED")
            self.assertEqual(replay["result"], committed)
            return replay["publicationStatus"]

    def test_exact_generation_not_revision(self):
        for current in (False, True):
            for status in ("ACK", "PENDING"):
                with self.subTest(current=current, status=status):
                    self.assertEqual(self.replay(current=current, status=status), status)

    def test_mismatched_projection_preserves_result_only(self):
        for key, value in dict(
            runId="else",
            workflowRevision=3,
            generation=2,
            stateDigest="1" * 64,
            eventBundleDigest="2" * 64,
            committedProofEnvelopeRef=None,
            ackRef=None,
        ).items():
            with self.subTest(key=key):
                self.assertEqual(self.replay(projection={key: value}), "UNAVAILABLE")
        self.assertEqual(self.replay(ack="0" * 64), "UNAVAILABLE")
        self.assertEqual(self.replay(current=True, projection={"generation": 9}), "UNAVAILABLE")

    def test_generation_cannot_be_shared_between_revisions(self):
        self.assertEqual(self.replay(generation=7), "UNAVAILABLE")
        self.assertEqual(self.replay(current=True, generation=9), "UNAVAILABLE")
        self.assertEqual(self.replay(result={"projectionGeneration": 6}), "UNAVAILABLE")

    def test_committed_result_must_belong_to_transition(self):
        for change in (
            dict(operationId="other"),
            dict(runId="other"),
            dict(requestDigest="0" * 64),
            dict(beforeRevision=0, afterRevision=1),
        ):
            with self.subTest(change=change), self.assertRaises(JournalUnavailable):
                self.replay(result=change)
