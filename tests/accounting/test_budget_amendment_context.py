"""Budget amendment accounting context reads over a synthetic workflow fixture."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_lifecycle.accounting.contracts import EvidenceRef, canonical, digest
from agent_lifecycle.accounting.journal import Journal, JournalUnavailable
from agent_lifecycle.accounting.workflow_state_store import WorkflowStore
from agent_lifecycle.contracts.canonical import canonical_digest
from agent_lifecycle.contracts.workflow_state_schemas import PROJECTION_STATUS_V1
from tests.accounting import test_workflow_store
from tests.accounting.test_journal import operation
from tests.accounting.test_opening_balances import history, import_data

WRITER = EvidenceRef("fixture:budget-amendment", "a" * 64)


def projection_row(state, generation=1, publication="ACK"):
    ref = dict(path="ack.json", sha256="2" * 64, bytes=10) if publication == "ACK" else None
    payload = dict(
        schemaVersion=PROJECTION_STATUS_V1,
        runId="run",
        workflowRevision=state["stateRevision"],
        generation=generation,
        stateDigest=digest(state),
        eventBundleDigest="1" * 64,
        committedProofEnvelopeRef=None,
        status=publication,
        ackRef=ref,
    )
    return ("run", generation, digest(state), "1" * 64, canonical(payload), publication, ref and ref["sha256"])


class BudgetAmendmentContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "accounting.db"

    def _store(self, *, publication: str = "ACK", unknown: bool = False):
        journal = Journal(self.path, WRITER)
        self.addCleanup(journal.close)
        scope, current_policy, initial = import_data("run", unknown=(WRITER,) if unknown else ())
        allocations = {"": 100}
        current_policy = replace(
            current_policy,
            run_cap=1000,
            task_caps={"WS-01": 700, "task": 700},
            protected_closeout=allocations,
        )
        prior = history(operation(name="before-gate", task=None, upper=400), 400)
        initial = replace(
            initial,
            opening=replace(initial.opening, task_spent={"WS-01": 0, "task": 0}, run_overhead=400),
            historical=(prior,),
            closeout_lineage=replace(initial.closeout_lineage, allocations=allocations),
        )
        outcome = journal.import_opening(scope, current_policy, initial)
        self.assertEqual(outcome.status, "IMPORTED", outcome.detail)

        binding = {**test_workflow_store.WorkflowSchemaTests._binding(journal), "budgetScopeId": "run"}
        state = test_workflow_store.WorkflowSchemaTests._state()
        state_digest = digest(state)
        with journal._transaction():
            journal._db.execute(
                "INSERT INTO workflow_bindings VALUES(?,?,?)",
                ("run", canonical_digest(binding), canonical(binding)),
            )
            journal._db.execute(
                "INSERT INTO workflow_states VALUES(?,?,?,?,?)",
                ("run", state["stateRevision"], state_digest, canonical(state), 1),
            )
            journal._db.execute(
                "INSERT INTO workflow_projection_outbox VALUES(?,?,?,?,?,?,?)",
                projection_row(state, publication=publication),
            )
        store = WorkflowStore(journal, binding, canonical_digest(binding))
        return journal, store, state, binding

    def test_acknowledged_context_has_exact_values_and_does_not_change_state(self) -> None:
        journal, store, state, binding = self._store()
        before = self.path.read_bytes()
        context = store.read_budget_amendment_context("WS-01")
        replay, revision = journal._load("run")
        self.assertEqual(revision, 1)
        self.assertEqual(
            context,
            {
                "stateDigest": digest(state),
                "canonicalStatePath": "state.json",
                "projection": json.loads(projection_row(state)[4]),
                "packageRoot": ".",
                "accounting": {
                    "bindingDigest": canonical_digest(binding),
                    "journalIdentity": journal.journal_identity,
                    "budgetScopeId": "run",
                    "unitDefinitionId": "reportedTokens:fixture:v1",
                    "revision": 1,
                    "stateDigest": digest(replay),
                    "policyId": "policy",
                    "policyRevision": 1,
                    "policyDigest": digest(replay["policy"]),
                    "runLimit": 1000,
                    "spent": 400,
                    "activeReservations": 0,
                    "protectedCloseout": 100,
                    "taskLimit": 700,
                    "taskSpent": 0,
                    "taskReservations": 0,
                    "taskProtectedCloseout": 0,
                },
            },
        )
        self.assertEqual(self.path.read_bytes(), before)

    def test_reservation_is_reflected_and_current_context_can_be_rechecked(self) -> None:
        journal, store, _, _ = self._store()
        first = store.read_budget_amendment_context("WS-01")
        self.assertEqual(
            journal.reserve(operation(name="reserve-WS-01", task="WS-01", upper=125)),
            "RESERVED",
        )

        stale_revision = first["accounting"]["revision"]
        with self.assertRaisesRegex(JournalUnavailable, "changed during verification"):
            store.require_current_budget_amendment_context(
                first["stateDigest"], stale_revision, "proposal", first["projection"]
            )

        updated = store.read_budget_amendment_context("WS-01")
        accounting = updated["accounting"]
        self.assertEqual(updated["stateDigest"], first["stateDigest"])
        self.assertEqual(accounting["revision"], stale_revision + 1)
        self.assertEqual(accounting["spent"], 400)
        self.assertEqual(accounting["activeReservations"], 125)
        self.assertEqual(accounting["taskSpent"], 0)
        self.assertEqual(accounting["taskReservations"], 125)
        self.assertIsNone(
            store.require_current_budget_amendment_context(
                updated["stateDigest"], accounting["revision"], "proposal", updated["projection"]
            )
        )

    def test_final_observation_requires_a_transition_operation_id(self) -> None:
        _, store, _, _ = self._store()
        context = store.read_budget_amendment_context("WS-01")
        args = context["stateDigest"], context["accounting"]["revision"]
        store.require_current_budget_amendment_context(*args, "a" * 256, context["projection"])
        for invalid in (None, True, "", "  ", "a" * 257):
            with self.subTest(operation=invalid), self.assertRaises(JournalUnavailable) as refused:
                store.require_current_budget_amendment_context(*args, invalid, context["projection"])
            self.assertEqual(refused.exception.write_outcome, "NOT_STARTED")

    def test_stale_digest_and_boolean_revision_are_rejected(self) -> None:
        _, store, _, _ = self._store()
        context = store.read_budget_amendment_context("WS-01")
        for state_digest, revision in (
            ("0" * 64, context["accounting"]["revision"]),
            (context["stateDigest"], True),
        ):
            with self.subTest(stateDigest=state_digest, revision=revision):
                with self.assertRaisesRegex(JournalUnavailable, "changed during verification") as rejected:
                    store.require_current_budget_amendment_context(
                        state_digest, revision, "proposal", context["projection"]
                    )
                self.assertEqual(rejected.exception.write_outcome, "NOT_STARTED")

    def test_unacknowledged_projection_is_rejected_without_changing_state(self) -> None:
        _, store, _, _ = self._store(publication="PENDING")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(JournalUnavailable, "acknowledged workflow") as rejected:
            store.read_budget_amendment_context("WS-01")
        self.assertEqual(rejected.exception.write_outcome, "NOT_STARTED")
        self.assertEqual(self.path.read_bytes(), before)

    def test_current_projection_must_match_on_read_and_final_check(self):
        journal, store, state, _ = self._store()
        context = store.read_budget_amendment_context("WS-01")
        payload = json.loads(projection_row(state)[4])
        for change in (
            None,
            dict(runId="other"),
            dict(workflowRevision=state["stateRevision"] + 1),
            dict(generation=2),
            dict(stateDigest="a" * 64),
            dict(eventBundleDigest="b" * 64),
            dict(status="PENDING", ackRef=None),
            dict(ackRef=dict(payload["ackRef"], sha256="c" * 64)),
        ):
            with self.subTest(change=change):
                with journal._transaction():
                    encoded = canonical({} if change is None else payload | change)
                    journal._db.execute("UPDATE workflow_projection_outbox SET payload=?", (encoded,))
                before = journal._db.total_changes
                with self.assertRaises(JournalUnavailable):
                    store.read_budget_amendment_context("WS-01")
                with self.assertRaises(JournalUnavailable):
                    store.require_current_budget_amendment_context(
                        context["stateDigest"], context["accounting"]["revision"], "proposal", context["projection"]
                    )
                self.assertEqual(before, journal._db.total_changes)

    def test_consistent_ack_replacement_invalidates_final_check(self):
        journal, store, _, _ = self._store()
        context = store.read_budget_amendment_context("WS-01")
        changed = json.loads(canonical(context["projection"]))
        changed["ackRef"]["path"] = "another.json"
        with journal._transaction():
            journal._db.execute("UPDATE workflow_projection_outbox SET payload=?", (canonical(changed),))
        self.assertEqual(store.read_budget_amendment_context("WS-01")["projection"], changed)
        with self.assertRaises(JournalUnavailable):
            store.require_current_budget_amendment_context(
                context["stateDigest"], context["accounting"]["revision"], "proposal", context["projection"]
            )

    def test_unknown_opening_is_not_fully_qualified(self) -> None:
        _, store, _, _ = self._store(unknown=True)
        with self.assertRaisesRegex(JournalUnavailable, "not fully qualified") as rejected:
            store.read_budget_amendment_context("WS-01")
        self.assertEqual(rejected.exception.write_outcome, "NOT_STARTED")

    def test_unknown_and_accounting_only_tasks_are_rejected(self) -> None:
        journal, store, _, _ = self._store()
        self.assertIn("task", journal._load("run")[0]["policy"]["task_caps"])
        for task_id in ("WS-99", "task"):
            with self.subTest(taskId=task_id):
                with self.assertRaisesRegex(JournalUnavailable, "requires a workflow task") as rejected:
                    store.read_budget_amendment_context(task_id)
                self.assertEqual(rejected.exception.write_outcome, "NOT_STARTED")

    def test_nested_read_preserves_caller_transaction_and_marker(self) -> None:
        journal, store, state, _ = self._store()
        db = journal._db
        marker = ("run", 2, digest(state), "3" * 64, canonical({}), "PENDING", None)
        db.execute("BEGIN")
        try:
            db.execute("INSERT INTO workflow_projection_outbox VALUES(?,?,?,?,?,?,?)", marker)
            with self.assertRaisesRegex(JournalUnavailable, "Nested workflow read refused") as nested:
                store.read_budget_amendment_context("WS-01")
            self.assertEqual(nested.exception.write_outcome, "NOT_STARTED")
            self.assertTrue(db.in_transaction)
            self.assertIsNotNone(
                db.execute("SELECT 1 FROM workflow_projection_outbox WHERE run_id='run' AND generation=2").fetchone()
            )
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")
        self.assertIsNone(
            db.execute("SELECT 1 FROM workflow_projection_outbox WHERE run_id='run' AND generation=2").fetchone()
        )

    def test_closed_read_reports_not_started(self) -> None:
        journal, store, _, _ = self._store()
        journal.close()
        with self.assertRaises(JournalUnavailable) as unavailable:
            store.read_budget_amendment_context("WS-01")
        self.assertEqual(unavailable.exception.write_outcome, "NOT_STARTED")


if __name__ == "__main__":
    unittest.main()
