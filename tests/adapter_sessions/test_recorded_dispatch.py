"""Historical reads confer no authority for a new process."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from agent_lifecycle.accounting.journal import Journal
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError
from tests.accounting.test_journal import PROOF, open_scope, receipt
from tests.adapter_sessions.test_process_admission import preparation_operation, qualified_context


class RecordedDispatchTests(unittest.TestCase):
    def test_reopen_without_telemetry_and_after_settlement(self):
        for actual in (37, 125):
            with self.subTest(actual=actual), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "usage.db"
                op = preparation_operation()
                with Journal(db, PROOF) as journal:
                    open_scope(journal)
                    admission = JournalPreparationAdmission(journal, op, qualified_context, clock=lambda: 100)
                    admission.invoke(lambda: None, input_digest=op.input_digest)
                    admission.require_recorded_dispatch()
                    self.assertEqual(journal.note_unavailable("run", "op", PROOF), "RECORDED")
                with Journal(db, PROOF) as journal:
                    source = Mock(side_effect=AssertionError("fresh authorization attempted"))
                    read = JournalPreparationAdmission(journal, op, source)
                    held = journal.snapshot("run")
                    self.assertEqual(held.active_reservations, 100)
                    read.require_recorded_dispatch()
                    for other in (
                        replace(read, operation=replace(op, input_digest="f" * 64)),
                        replace(read, operation=preparation_operation("different")),
                        replace(read, max_prefix_rows=1),
                    ):
                        with self.assertRaises(LifecycleError):
                            other.require_recorded_dispatch()
                    source.assert_not_called()
                    with self.assertRaises(LifecycleError):
                        read.check()
                    self.assertEqual(held, journal.snapshot("run"))
                    journal.record_settlement(receipt(op, actual=actual))
                    settled = journal.snapshot("run")
                    self.assertEqual(settled.spent, actual)
                    read.require_recorded_dispatch()
                    self.assertEqual(settled, journal.snapshot("run"))

    def test_missing_usage_telemetry_preserves_hold_and_admits_new_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "usage.db"
            first = preparation_operation("first")
            second = preparation_operation("second")
            with Journal(db, PROOF) as journal:
                open_scope(journal)
                effect = Mock(return_value=None)
                JournalPreparationAdmission(journal, first, qualified_context, clock=lambda: 100).invoke(
                    effect, input_digest=first.input_digest
                )
                effect.assert_called_once_with()
            with Journal(db, PROOF) as journal:
                self.assertEqual(journal.snapshot("run").active_reservations, 100)
                effect = Mock(return_value=None)
                JournalPreparationAdmission(journal, second, qualified_context, clock=lambda: 100).invoke(
                    effect, input_digest=second.input_digest
                )
                effect.assert_called_once_with()
                self.assertEqual(journal.snapshot("run").active_reservations, 200)
                settlement = receipt(first, actual=37)
                self.assertEqual(journal.record_settlement(settlement), "SETTLED")
                self.assertEqual(journal.record_settlement(settlement), "ALREADY_SETTLED")
                settled = journal.snapshot("run")
                self.assertEqual(settled.spent, 37)
                self.assertEqual(settled.active_reservations, 100)

    def test_reservation_claim_and_unrelated_proof_do_not_establish_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp, Journal(Path(tmp) / "usage.db", PROOF) as journal:
            open_scope(journal)
            op = preparation_operation()
            admission = JournalPreparationAdmission(journal, op, qualified_context)
            self.assertEqual(journal.reserve(op), "RESERVED")
            with self.assertRaises(LifecycleError):
                admission.require_recorded_dispatch()
            claim = journal.claim("run", "op", op.binding_digest, "preparation:" + op.dispatch_key)
            self.assertEqual(claim, "CLAIM_GRANTED")
            with self.assertRaises(LifecycleError):
                admission.require_recorded_dispatch()
            self.assertEqual(journal.note_dispatch("run", "op", PROOF), "RECORDED")
            with self.assertRaises(LifecycleError):
                admission.require_recorded_dispatch()
