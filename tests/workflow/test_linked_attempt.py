"""Exercise a managed task with separate controller and product checkouts."""

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.audit.implementation import build_final_implementation_audit, build_implementation_audit_report
from agent_lifecycle.contracts import LifecycleError, canonical_digest, write_json_create
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7
from agent_lifecycle.contracts.workflow_storage import task_evidence
from agent_lifecycle.workflow import accept_task, commit_task_result, rework_task, start_task
from agent_lifecycle.workflow.artifacts import artifact_path
from agent_lifecycle.workflow.audit_evidence import _capture_release_current_tree
from agent_lifecycle.workflow.events import read_events
from agent_lifecycle.workflow.reviews import build_current_task_change_set
from agent_lifecycle.workflow.source_worktree import capture_attempt_product
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow.helpers import (
    _add_gate,
    _fresh_result,
    _gate,
    _gate_receipt,
    _gate_receipt_path,
    _initialize_managed_git_state,
    _result,
    _review,
    _write_canonical_fixture,
    _write_state,
)
from tests.workflow.test_git_meta_pins import _git
from tests.workflow.test_plan_ownership import _descriptor, _write_receipts


class LinkedAttemptTests(unittest.TestCase):
    def _prepare(self, descriptor=None, *, pair=False, adopted=False, gate=None):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = parent / "controller"
        self.root.mkdir()
        self.worker = parent / "worker"
        self.path = _write_state(self.root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
        if adopted:
            state = load_state(self.path)
            state["tasks"][0].update(acceptanceIds=["AC-01", "AC-02"], evidenceIds=["EV-01", "EV-02"])
            _write_canonical_fixture(self.path, state)
        if gate is not None:
            _add_gate(self.path, gate)
        if pair:
            state = load_state(self.path)
            first = state["tasks"][0]
            first["writes"] = ["src/example.py"]
            paths = {k: v.replace("WS-01", "WS-02") for k, v in first["artifactPaths"].items()}
            state["tasks"].append(
                dict(
                    first,
                    id="WS-02",
                    writes=["src/new.py"],
                    artifactPaths=paths,
                    attemptHistory=[],
                    remediationFindingIds=[],
                )
            )
            _write_canonical_fixture(self.path, state)
        self.revision = _initialize_managed_git_state(self.root, self.path, linked=True, descriptor=descriptor)
        _git(self.root, "worktree", "add", "-q", "--detach", str(self.worker), self.revision)
        self.args = dict(task_id="WS-01", source_revision=self.revision, reason="linked fixture")

    def _start_linked_cli(self):
        args = ["workflow", "task-start", "--state", str(self.path), "--task", "WS-01"]
        args += ["--operation-id", "start", "--expected-revision", "1", "--reason", "linked fixture"]
        return _run_cli([*args, "--source-revision", self.revision, "--source-worktree", str(self.worker)])

    def _prepare_attempt(self):
        code, payload = self._start_linked_cli()
        self.assertEqual(code, 0, payload)
        task = load_state(self.path)["tasks"][0]
        event = list(read_events(self.root / "events.jsonl"))[-1]
        self.assertEqual(
            event["payload"]["sourceWorktreeBindingDigest"], canonical_digest(task["sourceWorktreeBinding"])
        )
        self.assertEqual(event["payload"]["attemptClocks"]["attemptDeadlineAt"], task["attemptDeadlineAt"])
        (self.worker / "src/example.py").write_bytes(b"value = 2\n")
        path = "work/WS-01/attempt-1/task-result.json"
        result = _fresh_result(self.worker, self.path, attempt=1)
        snapshot = build_current_task_change_set(self.path, task_id="WS-01")
        self.assertEqual(snapshot["claim"], result["changeSet"])
        write_json_create(self.root / path, result)
        return task, event, result, path

    def _commit_attempt(self):
        task, event, result, path = self._prepare_attempt()
        commit_task_result(self.path, **self.args, result_path=path, operation_id="result", expected_revision=2)
        self.assertEqual(load_state(self.path)["tasks"][0]["status"], "VERIFYING")

        review = _review(attempt=1, result_hash=canonical_digest(result), plan_digest=result["planDigest"])
        return task, event, result, review

    def test_commit_uses_the_checkout_recorded_for_this_attempt(self):
        self._prepare()
        task, event, result, review = self._commit_attempt()
        review.update(
            verdict="REWORK",
            findings=[{"id": "F1", "severity": "HIGH", "status": "open", "message": "revise implementation"}],
        )
        review_path = "work/WS-01/attempt-1/task-review.json"
        write_json_create(self.root / review_path, review)
        rework_task(
            self.path,
            **self.args,
            review_path=review_path,
            finding_ids=["F1"],
            operation_id="revise",
            expected_revision=3,
        )
        archived = load_state(self.path)["tasks"][0]
        self.assertNotIn("sourceWorktreeBinding", archived)
        self.assertEqual(archived["attemptHistory"][0]["sourceWorktreeBinding"], task["sourceWorktreeBinding"])
        last = list(read_events(self.root / "events.jsonl"))[-1]
        self.assertEqual(
            last["payload"]["sourceWorktreeBindingDigest"], event["payload"]["sourceWorktreeBindingDigest"]
        )

        second = self.worker.with_name("second")
        _git(self.root, "worktree", "add", "-q", "--detach", str(second), self.revision)
        start_task(self.path, **self.args, operation_id="restart", expected_revision=4, source_worktree=second)
        (second / "src/example.py").write_bytes(b"value = 3\n")
        code, payload = _run_cli(["workflow", "task-snapshot", "--state", str(self.path), "--task", "WS-01"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["attempt"], 2)
        self.assertEqual(payload["claim"], _fresh_result(second, self.path, attempt=2)["changeSet"])
        self.assertNotEqual(payload["claim"], result["changeSet"])

    def test_start_requires_the_frozen_revision(self):
        self._prepare()
        _git(self.worker, "commit", "-q", "--allow-empty", "-m", "other revision")
        journal = self.root / "events.jsonl"
        before = self.path.read_bytes()
        self.assertFalse(journal.exists())
        code, payload = self._start_linked_cli()
        self.assertNotEqual(code, 0)
        self.assertEqual(payload["code"], "git-source-baseline-mismatch")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(journal.exists())

    def test_journal_and_active_attempt_must_agree_before_capture(self):
        self._prepare()
        start_task(self.path, **self.args, operation_id="start", expected_revision=1, source_worktree=self.worker)
        state = load_state(self.path)
        task = state["tasks"][0]
        for observed in ({**task, "attempt": 2}, {k: v for k, v in task.items() if k != "sourceWorktreeBinding"}):
            with self.subTest(attempt=observed["attempt"]), self.assertRaises(LifecycleError) as refusal:
                capture_attempt_product(self.root, state, observed)
            self.assertEqual(refusal.exception.code, "git-source-binding-mismatch")

    def _typed_audit(self, *, adopted=False, rework=False):
        descriptor = _descriptor()
        descriptor["components"][0]["oraclePaths"] = ["src/example.py"]
        self._prepare(descriptor, adopted=adopted)
        _, _, _, review = self._commit_attempt()
        if adopted:
            review["acceptanceChecks"] = [
                dict(review["acceptanceChecks"][0], acceptanceId=key) for key in ("AC-01", "AC-02")
            ]
        if rework:
            review.update(
                verdict="REWORK",
                findings=[{"id": "F1", "severity": "HIGH", "status": "open", "message": "revise implementation"}],
            )
        rp = "work/WS-01/attempt-1/task-review.json"
        write_json_create(self.root / rp, review)
        state = load_state(self.path)
        task = state["tasks"][0]
        snapshot = capture_attempt_product(self.root, state, task)
        _write_receipts(self.root, state, task, snapshot, product=self.worker, descriptor=descriptor)
        audit = build_implementation_audit_report(
            evidence_paths=[f"work/{key}.json" for key in task["evidenceIds"]],
            manifest_path=self.root / state["manifestPath"],
            state_path=self.path,
            task_id="WS-01",
            result_path="work/WS-01/attempt-1/task-result.json",
            review_path=rp,
        )
        if rework:
            self.assertEqual(audit["verdict"], "REWORK", audit["blockers"])
        else:
            self.assertEqual(audit["status"], "PASS", audit["blockers"])
        self.assertEqual([item["path"] for item in audit["ownership"]["report"]["entries"]], ["src/example.py"])
        write_json_create(self.root / "work/audit.json", audit)
        return rp, audit

    def test_restart_rechecks_archived_controller_receipts(self):
        rp, audit = self._typed_audit(rework=True)
        rework_task(
            self.path,
            **self.args,
            review_path=rp,
            implementation_audit_path="work/audit.json",
            finding_ids=sorted({"F1"} | {f["id"] for f in audit["findings"]}),
            operation_id="revise",
            expected_revision=3,
        )
        receipt = self.root / audit["evidence"]["suppliedEvidence"][0]["path"]
        original = receipt.read_bytes()
        journal = self.root / "events.jsonl"
        before = self.path.read_bytes(), journal.read_bytes()
        second = self.worker.with_name("second")
        _git(self.root, "worktree", "add", "-q", "--detach", str(second), self.revision)

        def restart():
            start_task(self.path, **self.args, operation_id="restart", expected_revision=4, source_worktree=second)

        receipt.write_bytes(original + b" ")
        with self.assertRaises(LifecycleError) as changed:
            restart()
        self.assertEqual(changed.exception.code, "archived-artifact-changed")
        receipt.unlink()
        with self.assertRaises(LifecycleError):
            restart()
        self.assertEqual((self.path.read_bytes(), journal.read_bytes()), before)
        receipt.write_bytes(original)
        restart()
        self.assertEqual(load_state(self.path)["tasks"][0]["attempt"], 2)

    def _accepted_typed(self, *, adopted=False):
        rp, _ = self._typed_audit(adopted=adopted)
        accept_task(
            self.path,
            task_id="WS-01",
            operation_id="accept",
            expected_revision=3,
            review_path=rp,
            implementation_audit_path="work/audit.json",
            reason="fixture",
        )
        state = load_state(self.path)
        accepted = state["tasks"][0]
        self.assertEqual(accepted["status"], "ACCEPTED")
        receipt = task_evidence(self.root, state, accepted, "ownershipReceipt")
        self.assertEqual([item["path"] for item in receipt["entries"]], ["src/example.py"])

        return state

    def test_audit_and_acceptance_use_worker_product_and_controller_records(self):
        state = self._accepted_typed()

        def final_audit():
            return build_final_implementation_audit(
                manifest_path=self.root / state["manifestPath"], state_path=self.path, report_paths=["work/audit.json"]
            )

        final = final_audit()
        self.assertEqual(final["status"], "PASS", final["blockers"])
        (self.worker / "src/example.py").write_bytes(b"value = 3\n")
        updated = final_audit()
        self.assertEqual(updated["status"], "FAIL")
        self.assertEqual(load_state(self.path), state)

    def test_release_composes_both_accepted_products(self):
        self._prepare(pair=True)
        second = self.worker.with_name("second")
        _git(self.root, "worktree", "add", "-q", "--detach", str(second), self.revision)
        (self.worker / "src/example.py").unlink()
        (second / "src/new.py").write_bytes(b"value = 2\n")
        for task, worker in zip(load_state(self.path)["tasks"], (self.worker, second), strict=True):
            tid = task["id"]

            def transition(action, tid=tid):
                return dict(
                    task_id=tid,
                    reason="fixture",
                    operation_id=f"{action}-{tid}",
                    expected_revision=load_state(self.path)["stateRevision"],
                )

            start_task(self.path, **transition("start"), source_revision=self.revision, source_worktree=worker)
            snapshot = build_current_task_change_set(self.path, task_id=tid)
            result = _result(attempt=1)
            result.update(
                taskId=tid,
                planDigest=load_state(self.path)["planDigest"],
                sourceRevision=self.revision,
                changeSet=snapshot["claim"],
                changedFiles=snapshot["changedFiles"],
            )
            result["itemOutcomes"][0]["changedFiles"] = snapshot["changedFiles"]
            rp, vp = (artifact_path(task, role, 1) for role in ("result", "review"))
            write_json_create(self.root / rp, result)
            commit_task_result(self.path, **transition("result"), source_revision=self.revision, result_path=rp)
            review = _review(attempt=1, result_hash=canonical_digest(result), plan_digest=result["planDigest"])
            write_json_create(self.root / vp, dict(review, taskId=tid))
            accept_task(self.path, **transition("accept"), review_path=vp)

        state = load_state(self.path)

        def release():
            return _capture_release_current_tree(
                self.root, source_revision=self.revision, state=state, state_path=self.path
            )

        target = self.root / "src/new.py"
        target.write_bytes((second / "src/new.py").read_bytes())
        with self.assertRaises(LifecycleError) as missing:
            release()
        self.assertEqual(missing.exception.code, "release-product-mismatch")
        (self.root / "src/example.py").unlink()
        self.assertEqual(
            release()["changedFiles"],
            sorted(_git(self.root, "ls-files", "-m", "-o", "--exclude-standard").splitlines()),
        )
        target.write_bytes(b"value = 3\n")
        with self.assertRaises(LifecycleError) as changed:
            release()
        self.assertEqual(changed.exception.code, "release-product-mismatch")

    def test_adopted_release_uses_execution_checkout(self):
        self._prepare(adopted=True)
        _, _, _, review = self._commit_attempt()
        rp = "work/WS-01/attempt-1/task-review.json"
        write_json_create(self.root / rp, review)
        accept_task(
            self.path, task_id="WS-01", operation_id="accept", expected_revision=3, review_path=rp, reason="fixture"
        )
        state = self._adopt(2)

        extra = dict(state["tasks"][0], controllerGateReceipts=[{"phase": "post-attempt"}])
        with self.assertRaises(LifecycleError) as mismatch:
            capture_attempt_product(self.root, dict(state, tasks=[extra]), extra)
        self.assertEqual(mismatch.exception.code, "controller-gate-binding-mismatch")

        def release():
            return _capture_release_current_tree(
                self.root, source_revision=self.revision, state=state, state_path=self.path
            )

        with self.assertRaises(LifecycleError) as missing:
            release()
        self.assertEqual(missing.exception.code, "release-product-mismatch")
        (self.root / "src/example.py").write_bytes((self.worker / "src/example.py").read_bytes())
        self.assertIn("src/example.py", release()["changedFiles"])
        (self.worker / "src/example.py").write_bytes(b"value = 4\n")
        with self.assertRaises(LifecycleError) as stale:
            release()
        self.assertEqual(stale.exception.code, "task-result-stale-snapshot")

    def _adopt(self, revision, descriptor=None, manifest=None):
        import json

        from agent_lifecycle.freeze.package_integrity import build_plan_lock_v2
        from agent_lifecycle.workflow import adopt_plan
        from tests.contracts.test_operator_signature import envelope
        from tests.workflow.test_plan_adoption import _write_authority_bundle

        manifest = manifest or _write_authority_bundle(
            self.root, kind="integrity", global_fields={"baseRevision": {"sha": self.revision, "ref": "fixture"}}
        )
        data = json.loads(manifest.read_bytes())
        data["planRevision"] = revision
        data["planReview"]["reviewedRevision"] = revision
        if descriptor:
            data["acceptance"]["evidence"] = [
                {"id": key, "artifactPath": f"work/{key}.json", "validation": descriptor}
                for key in data["workstreams"][0]["evidenceIds"]
            ]
            data["validation"]["commands"] = ["python3 -m unittest"]
        elif revision > 2:
            for item in data["acceptance"]["evidence"]:
                item.pop("validation", None)
        data.update({k: load_state(self.path)[k] for k in ("operatorSignaturePolicy", "operatorSignatureAuthority")})
        data["planFiles"] = sorted(
            set(data["planFiles"])
            | {manifest.with_name("operator-freeze-signature.json").relative_to(self.root).as_posix()}
        )
        _write_canonical_fixture(manifest, data)
        _write_canonical_fixture(manifest.with_name("operator-freeze-signature.json"), envelope(data))
        _write_canonical_fixture(
            manifest.with_name("plan.lock.json"), build_plan_lock_v2(data, repository_root=self.root)
        )
        idx = self.root / "plans/package/workflow/task-packets/index.json"
        _write_canonical_fixture(idx, dict(json.loads(idx.read_bytes()), manifestDigest=canonical_digest(data)))
        adopt_plan(
            self.path,
            manifest_path=manifest,
            operation_id=f"adopt-{revision}",
            expected_revision=load_state(self.path)["stateRevision"],
            source_revision=self.revision,
            reset_tasks=True,
            preserve_accepted_compatible=True,
            start_mode="approval-required",
        )
        state = load_state(self.path)
        self.assertEqual(state["tasks"][0]["status"], "ACCEPTED")

        return state

    def test_adopted_typed_audit(self):
        original = self._accepted_typed(adopted=True)
        # Legacy accepted tasks can omit empty history. Adoption initializes it to [].
        self.assertEqual(original["tasks"][0].pop("attemptHistory"), [])
        _write_canonical_fixture(self.path, original)
        descriptor = _descriptor()
        descriptor["components"][0]["oraclePaths"] = ["src/example.py"]
        manifest = None

        def check():
            return build_final_implementation_audit(
                manifest_path=manifest, state_path=self.path, report_paths=["work/audit.json"]
            )

        for revision in (2, 3):
            state = self._adopt(revision, descriptor, manifest)
            manifest = self.root / state["manifestPath"]
            final = check()
            self.assertEqual(final["status"], "PASS", final["blockers"])
        (self.worker / "src/example.py").write_bytes(b"value = 3\n")
        self.assertEqual(check()["status"], "FAIL")
        self.assertEqual(load_state(self.path), state)

        (self.worker / "src/example.py").write_bytes(b"value = 2\n")
        descriptor["requirements"]["caseIds"].append("additional-case")
        for revision, contract in ((4, descriptor), (5, None)):
            self._adopt(revision, contract, manifest)
            changed = check()
            self.assertEqual(changed["status"], "FAIL")
            self.assertIn("evidence-contract-invalid", [b["code"] for b in changed["blockers"]])

    def test_result_and_acceptance_pin_verified_journal(self):
        from agent_lifecycle.workflow import operation_kernel as kernel

        self._prepare()
        _, _, result, path = self._prepare_attempt()
        journal = self.root / "events.jsonl"
        rp = "work/WS-01/attempt-1/task-review.json"
        for action, args in (
            (commit_task_result, dict(**self.args, result_path=path, operation_id="result", expected_revision=2)),
            (
                accept_task,
                dict(task_id="WS-01", review_path=rp, operation_id="accept", expected_revision=3, reason="fixture"),
            ),
        ):
            if action is accept_task:
                write_json_create(
                    self.root / rp,
                    _review(attempt=1, result_hash=canonical_digest(result), plan_digest=result["planDigest"]),
                )
            before = self.path.read_bytes(), journal.read_bytes()
            refusal = LifecycleError("authority-input-changed", "fixture")
            with (
                patch.object(kernel, "require_authority_append_input", side_effect=refusal),
                self.assertRaises(LifecycleError) as caught,
            ):
                action(self.path, **args)
            self.assertIs(caught.exception, refusal)
            self.assertEqual((self.path.read_bytes(), journal.read_bytes()), before)
            with (
                patch.object(
                    kernel, "require_authority_append_input", wraps=kernel.require_authority_append_input
                ) as check,
                patch.object(kernel, "append_event", wraps=kernel.append_event) as append,
            ):
                action(self.path, **args)
            self.assertEqual(check.call_args.args[0], journal)
            self.assertIs(check.call_args.args[1], append.call_args.kwargs["expected_journal"])
        self.assertEqual(load_state(self.path)["tasks"][0]["status"], "ACCEPTED")

    def test_linked_products_recheck_committed_controller_receipts(self):
        phases = {"pre-launch": "start", "post-attempt": "result", "pre-acceptance": "accept"}
        gate = _gate("quality", list(phases))
        gate["receiptPath"] = "work/" + gate["receiptPath"]
        self._prepare(gate=gate)
        state = load_state(self.path)
        for phase, operation in phases.items():
            args = dict(phase=phase, operation_id=operation, attempt=1)
            receipt = _gate_receipt(gate, **args)
            receipt.update(planDigest=state["planDigest"], sourceRevision=self.revision)
            write_json_create(self.root / _gate_receipt_path(gate, **args), receipt)
        _, _, _, review = self._commit_attempt()
        verifying = load_state(self.path)
        task = verifying["tasks"][0]
        receipts = task["controllerGateReceipts"]
        self.assertEqual([r["phase"] for r in receipts], ["pre-launch", "post-attempt"])
        self.assertIsNotNone(capture_attempt_product(self.root, verifying, task))
        for invalid in (receipts[:1], receipts[::-1], receipts + receipts[-1:]):
            with self.subTest(receipts=[r["phase"] for r in invalid]):
                changed = dict(task, controllerGateReceipts=invalid)
                with self.assertRaises(LifecycleError):
                    capture_attempt_product(self.root, dict(verifying, tasks=[changed]), changed)
        rp = "work/WS-01/attempt-1/task-review.json"
        write_json_create(self.root / rp, review)
        accept = dict(task_id="WS-01", operation_id="accept", expected_revision=3, review_path=rp, reason="fixture")
        with patch("agent_lifecycle.workflow.gates.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(days=1)
            self.assertIsNotNone(capture_attempt_product(self.root, verifying, task))
            with self.assertRaises(LifecycleError) as expired:
                accept_task(self.path, **accept)
            self.assertEqual(expired.exception.code, "controller-gate-stale")
        self.assertEqual(load_state(self.path), verifying)
        accept_task(self.path, **accept)
        state = load_state(self.path)
        task = state["tasks"][0]
        self.assertIsNotNone(capture_attempt_product(self.root, state, task))
        self.assertEqual([r["phase"] for r in task["controllerGateReceipts"]], list(phases))
        for identity in task["controllerGateReceipts"]:
            with self.subTest(phase=identity["phase"]):
                path = self.root / identity["path"]
                original = path.read_bytes()
                try:
                    path.write_bytes(original + b"\n")
                    with self.assertRaises(LifecycleError) as refusal:
                        capture_attempt_product(self.root, state, task)
                    self.assertEqual(refusal.exception.code, "archived-artifact-changed")
                finally:
                    path.write_bytes(original)
        self.assertEqual(load_state(self.path), state)

    def test_interrupted_linked_review_preserves_attempt_with_or_without_token_telemetry(self):
        for known in (False, True):
            with self.subTest(known=known):
                self._prepare()
                state = load_state(self.path)
                state["runDeadlineAt"] = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
                state["budgets"]["maxReportedTokensPerTask"] = 1000
                _write_canonical_fixture(self.path, state)
                self._commit_attempt()
                state = load_state(self.path)
                task = state["tasks"][0]
                if known:
                    task["usageTotals"] = {"reportedTokens": 17, "toolCalls": 2, "iterations": 0}
                    _write_canonical_fixture(self.path, state)
                result = self.root / task["result"]["path"]
                result_bytes = result.read_bytes()
                journal = self.root / state["eventLog"]
                args = ["--state", str(self.path), "--reason", "interrupted review"]
                code, payload = _run_cli(
                    [
                        "workflow",
                        "block",
                        *args,
                        "--operation-id",
                        "pause",
                        "--expected-revision",
                        "3",
                        "--blocker-code",
                        "review-response-missing",
                        "--review-task",
                        task["id"],
                    ]
                )
                self.assertEqual(code, 0, payload)
                paused = load_state(self.path)
                self.assertEqual(paused["phase"], "BLOCKED")
                code, payload = _run_cli(
                    [
                        "workflow",
                        "resolve",
                        *args,
                        "--operation-id",
                        "resume",
                        "--expected-revision",
                        "4",
                    ]
                )
                self.assertEqual(code, 0, payload)
                if known:
                    self.assertNotIn("usageWarning", payload)
                else:
                    self.assertEqual(payload["usageWarning"]["taskIds"], [task["id"]])
                final = load_state(self.path)
                self.assertEqual(final["phase"], "RUNNING")
                self.assertEqual(final["tasks"][0], task)
                self.assertEqual(final["runDeadlineAt"], state["runDeadlineAt"])
                self.assertEqual(final["authorization"], state["authorization"])
                self.assertEqual(result.read_bytes(), result_bytes)
                events = [event["eventType"] for event in read_events(journal)]
                self.assertEqual(events.count("task-started"), 1)
                self.assertEqual(events.count("task-result-committed"), 1)
                self.assertEqual(events.count("run-resolved"), 1)
