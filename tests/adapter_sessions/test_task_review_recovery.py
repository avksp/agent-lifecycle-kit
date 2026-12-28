"""Read a completed review through the trusted host API without a second send."""

import hashlib
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.accounting.contracts import BudgetPolicy, BudgetScope, OpeningBalance
from agent_lifecycle.accounting.journal import Journal
from agent_lifecycle.adapter_sessions.external_jobs import run_external_job
from agent_lifecycle.adapter_sessions.task_review_recovery import (
    import_recovered_task_review,
    recover_task_review,
    task_review_descriptor,
)
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow.state import load_state, write_state_replace
from tests.accounting.test_journal import PROOF
from tests.adapter_sessions.test_review_recovery_admission import _admission, _operation, _review_request
from tests.cli import test_workflow_recovery_commands as recovery_cli
from tests.workflow.test_continuation import _block_pending_review


class TaskReviewRecoveryTests(unittest.TestCase):
    def test_recover_exact_body_only_for_recorded_task(self):
        for case in ("native", "invalid", "noncanonical"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                self._recover(Path(tmp), case)

    def test_import_requires_current_authorization_even_after_dispatch(self):
        for case in ("expired", "revoked"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                self._recover(Path(tmp), case)

    def _recover(self, root, case):
        workflow = root / "workflow"
        workflow.mkdir()
        _, path, _, review_path = _block_pending_review(workflow, audit_required=True)
        answer = root / "answer.json"
        (workflow / review_path).rename(answer)
        if case == "noncanonical":
            answer.write_bytes(b" " + answer.read_bytes())
        if case == "invalid":
            answer.write_bytes(b'{"verdict":"ACCEPTED"}')
        state = load_state(path)
        task_id = state["tasks"][0]["id"]
        request = _review_request(state, 1)
        self.assertEqual(request["descriptorDigest"], task_review_descriptor(state, task_id))
        op = _operation(request, task_id)
        unit = op.unit_definition_id
        db = root / "ledger.db"
        jobs = root / "jobs"
        with Journal(db, PROOF) as journal:
            journal.open_scope(
                BudgetScope("run", "run", unit),
                BudgetPolicy("policy", 1, 1000, {task_id: 1000}, {}, PROOF),
                OpeningBalance("opening", "fixture:source", unit, {task_id: 0}, 0, (), PROOF, PROOF),
            )
            result = run_external_job(
                request,
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(open('answer.json','rb').read())"],
                env=dict(os.environ),
                cwd=root,
                job_root=jobs,
                preparation=_admission(journal, op),
            )
            self.assertEqual(result["result"]["state"], "SUCCEEDED")
            self.assertEqual(journal.note_unavailable("run", op.operation_id, PROOF), "RECORDED")
        with Journal(db, PROOF) as journal:
            before = journal.snapshot("run")
            if case in ("expired", "revoked"):
                if case == "expired":
                    state["authorization"]["expiresAt"] = "2000-01-01T00:00:00Z"
                else:
                    state["authorization"]["granted"] = False
                write_state_replace(path, state)

            def read(operation=op, revision=state["stateRevision"]):
                return recover_task_review(
                    path,
                    expected_revision=revision,
                    request=request,
                    job_root=jobs,
                    preparation=_admission(journal, operation),
                )

            with self.assertRaises(LifecycleError):
                read(revision=state["stateRevision"] - 1)
            with self.assertRaises(LifecycleError):
                read(replace(op, role="worker"))
            with self.assertRaises(LifecycleError):
                read(replace(op, operation_id="unrecorded"))
            if case != "invalid":
                self.assertEqual(read(), answer.read_bytes())
            else:
                with self.assertRaises(LifecycleError):
                    read()
            self.assertFalse((workflow / review_path).exists())
            if case == "noncanonical":
                with self.assertRaises(LifecycleError) as refusal:
                    import_recovered_task_review(
                        path,
                        expected_revision=state["stateRevision"],
                        request=request,
                        preparation=_admission(journal, op),
                        job_root=jobs,
                        expected_sha256=hashlib.sha256(answer.read_bytes()).hexdigest(),
                    )
                self.assertEqual(refusal.exception.code, "non-canonical-artifact")
                self.assertFalse((workflow / review_path).exists())
            if case in ("native", "expired", "revoked"):
                self._check_import(
                    path, state, _admission(journal, op), request, jobs, workflow / review_path, answer, case
                )
            self.assertEqual(load_state(path), state)
            self.assertEqual(journal.snapshot("run"), before)

    def _check_import(self, path, state, admission, request, jobs, target, answer, case):
        payload = answer.read_bytes()
        fingerprint = hashlib.sha256(payload).hexdigest()

        def install(expected=fingerprint):
            return import_recovered_task_review(
                path,
                expected_revision=state["stateRevision"],
                request=request,
                preparation=admission,
                job_root=jobs,
                expected_sha256=expected,
            )

        if case != "native":
            with self.assertRaises(LifecycleError) as refusal:
                install()
            expected = "authorization-expired" if case == "expired" else "authorization-required"
            self.assertEqual(refusal.exception.code, expected)
            self.assertFalse(target.exists())
            return

        with self.assertRaises(LifecycleError) as mismatch:
            install("0" * 64)
        self.assertEqual(mismatch.exception.code, "review-import-mismatch")
        deadline = datetime.fromisoformat(state["tasks"][0]["attemptDeadlineAt"].replace("Z", "+00:00"))
        with patch("agent_lifecycle.workflow.run_transitions.datetime", wraps=datetime) as clock:
            clock.now.return_value = deadline
            with self.assertRaises(LifecycleError) as expired:
                install()
            self.assertEqual(expired.exception.code, "review-recovery-deadline-expired")
        self.assertFalse(target.exists())
        target.write_bytes(payload[:10])
        with self.assertRaises(LifecycleError):
            install()
        self.assertEqual(target.read_bytes(), payload[:10])
        target.unlink()
        identity = install()
        self.assertEqual(target.read_bytes(), payload)
        before = target.stat()
        self.assertEqual(install(), identity)
        self.assertEqual(target.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(target.stat().st_ino, before.st_ino)

    def test_exhausted_task_capacity_stops_before_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scenario = recovery_cli.TechnicalReviewRecoveryTests()
            path, _ = scenario.fixture(root, exhausted=True)
            scenario.pause(path)
            state = load_state(path)
            request = _review_request(state, 1)
            op = _operation(request, state["tasks"][0]["id"])
            with Journal(root / "usage.db", PROOF) as journal:
                with self.assertRaises(LifecycleError) as refused:
                    import_recovered_task_review(
                        path,
                        expected_revision=state["stateRevision"],
                        request=request,
                        preparation=_admission(journal, op),
                        job_root=root / "jobs",
                        expected_sha256="0" * 64,
                    )
                self.assertEqual(refused.exception.code, "review-recovery-budget-exhausted")
            self.assertEqual(load_state(path), state)
            self.assertFalse((root / "jobs").exists())
