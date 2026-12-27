"""Selected ALK preparation route with synthetic authority and local processes."""

import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_lifecycle.accounting.contracts import BudgetPolicy, BudgetScope, OpeningBalance
from agent_lifecycle.accounting.journal import Journal
from agent_lifecycle.adapter_sessions.external_jobs import external_job_attempt_path, run_external_job
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.external_job_schemas import build_external_job_request
from agent_lifecycle.workflow.run_transitions import block_run, require_resolvable_blocker
from agent_lifecycle.workflow.state import load_state
from tests.accounting.test_journal import PROOF, receipt
from tests.adapter_sessions.test_external_jobs import _request
from tests.adapter_sessions.test_process_admission import preparation_operation, qualified_context
from tests.workflow.test_review_history import _pending_review, _resolve


def _review_request(state, attempt):
    task = state["tasks"][0]
    subject = canonical_digest(
        {
            "run": state["runId"],
            "task": task["id"],
            "attempt": task["attempt"],
            "packet": task["packet"],
            "result": task["result"],
            "plan": state["planDigest"],
        }
    )
    return build_external_job_request(
        job_id="review",
        attempt=attempt,
        adapter_id="synthetic-adapter",
        operation="bounded-audit",
        execution_kind="PROCESS",
        descriptor_digest=subject,
        plan_digest=state["planDigest"],
        plan_lock_digest="3" * 64,
        source_revision=state["sourceRevision"],
        source_snapshot_digest="4" * 64,
        limits=_request("review", max_wall_seconds=30)["limits"],
    )


def _operation(request, task_id):
    return replace(
        preparation_operation("review-" + str(request["attempt"])),
        task_id=task_id,
        role="task_review",
        input_digest=request["requestDigest"],
        retry_ordinal=request["attempt"] - 1,
    )


def _admission(journal, op, prior=None, grant=False):
    def qualify(prefix):
        context = qualified_context(prefix)
        context["inputDigest"] = op.input_digest
        if prior:
            request, result = prior
            context["repeat"] = dict(
                required=True,
                qualified=True,
                disposition="INVALIDATED",
                inputDigests=[request["requestDigest"]],
                benefitDigest="f" * 64,
            )
            if grant:
                context["retry"] = dict(
                    qualified=True,
                    authorizationDigest=PROOF.digest,
                    priorRequestDigest=request["requestDigest"],
                    priorResultDigest=result["resultDigest"],
                    disposition="TRANSIENT_SETTLED",
                    maxGenerationRetries=1,
                )
        return context

    return JournalPreparationAdmission(journal, op, qualify, clock=lambda: 100)


class ReviewRecoveryAdmissionTests(unittest.TestCase):
    def test_recovery_and_new_review_have_separate_authority(self):
        for actual in (80, 125):
            with self.subTest(actual=actual), tempfile.TemporaryDirectory() as tmp:
                self._check_review(Path(tmp).resolve(), actual)

    def _check_review(self, root, actual):
        work = root / "workflow"
        work.mkdir()
        path = _pending_review(work)
        state = load_state(path)
        task = state["tasks"][0]
        scope = state["runId"]
        first, retry = (_review_request(state, i) for i in (1, 2))
        op = _operation(first, task["id"])
        unit = op.unit_definition_id
        db = root / "review.db"
        jobs = root / "jobs"
        with Journal(db, PROOF) as journal:
            journal.open_scope(
                BudgetScope(scope, scope, unit),
                BudgetPolicy("policy", 1, 1000, {task["id"]: 1000}, {}, PROOF),
                OpeningBalance("opening", "fixture:source", unit, {task["id"]: 0}, 0, (), PROOF, PROOF),
            )
            failed = run_external_job(
                first,
                [sys.executable, "-c", "raise SystemExit(75)"],
                env=dict(os.environ),
                cwd=root,
                job_root=jobs,
                preparation=_admission(journal, op),
            )
            self.assertEqual(failed["result"]["state"], "FAILED")
            self.assertEqual(journal.note_unavailable(scope, op.operation_id, PROOF), "RECORDED")

        block_run(
            path,
            operation_id="pause",
            expected_revision=state["stateRevision"],
            blocker_code="review-response-missing",
            review_task_id=task["id"],
            reason="interrupted",
        )
        state = load_state(path)
        self.assertEqual((state["phase"], task["status"]), ("BLOCKED", "VERIFYING"))
        self.assertEqual(state["tasks"][0], task)

        def repeat(ledger, grant):
            admission = _admission(ledger, _operation(retry, task["id"]), (first, failed["result"]), grant)
            return run_external_job(
                retry,
                [sys.executable, "-c", "print('local test')"],
                env=dict(os.environ),
                cwd=root,
                job_root=jobs,
                preparation=admission,
            )

        def refused(ledger, grant):
            before = ledger.snapshot(scope)
            with self.assertRaises(LifecycleError) as caught:
                repeat(ledger, grant)
            self.assertEqual(caught.exception.code, "REVIEW_ROUTE_SUSPENDED")
            self.assertFalse(external_job_attempt_path(retry, job_root=jobs).exists())
            self.assertEqual(ledger.snapshot(scope), before)

        self.assertEqual(require_resolvable_blocker(path, state), "RUNNING")
        late = receipt(op, actual=actual)
        with Journal(db, PROOF) as journal:
            held = journal.rebuild(scope)
            self.assertEqual((held.gate_status, held.active_reservations), ("INCOMPLETE", 100))
            refused(journal, True)
            self.assertEqual(load_state(path), state)
            expected = "SETTLED_BOUND_BROKEN" if actual > op.upper_bound_tokens else "SETTLED"
            self.assertEqual(journal.record_settlement(late), expected)
        with Journal(db, PROOF) as journal:
            saved = journal.rebuild(scope)
            self.assertEqual((saved.spent, saved.active_reservations), (actual, 0))
            self.assertEqual(journal.record_settlement(late), "ALREADY_SETTLED")
            if actual > op.upper_bound_tokens:
                self.assertEqual(saved.gate_status, "BOUND_BROKEN")
                refused(journal, True)
                self.assertEqual(load_state(path), state)
                return
            self.assertEqual(saved.gate_status, "READY")
            _resolve(path)
            reopened = load_state(path)
            self.assertEqual(reopened["tasks"][0], task)
            self.assertEqual(_review_request(reopened, 2), retry)
            self.assertEqual(journal.snapshot(scope), saved)
            refused(journal, False)
            self.assertEqual(repeat(journal, True)["result"]["state"], "SUCCEEDED")
            self.assertEqual(load_state(path), reopened)
            settled = journal.snapshot(scope)
            self.assertEqual((settled.spent, settled.active_reservations), (actual, op.upper_bound_tokens))
            with self.assertRaises(LifecycleError):
                repeat(journal, True)
            self.assertEqual(journal.snapshot(scope), settled)
            self.assertEqual(load_state(path), reopened)
