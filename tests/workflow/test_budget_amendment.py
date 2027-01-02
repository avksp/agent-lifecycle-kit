"""Exercise budget amendment inspection with native v7 and an isolated accounting journal."""

import hashlib
import json
import tempfile
import unittest
from contextlib import chdir
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.accounting.contracts import EvidenceRef, canonical, digest
from agent_lifecycle.accounting.journal import Journal, JournalUnavailable
from agent_lifecycle.accounting.workflow_state_store import WorkflowStore
from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object, write_json_create
from agent_lifecycle.contracts.operator_signature import verify_operator_subject
from agent_lifecycle.contracts.operator_signature_schemas import operator_authority_marker
from agent_lifecycle.contracts.persistence import prepared_artifact_identity
from agent_lifecycle.freeze.package_integrity import build_plan_lock_v2
from agent_lifecycle.workflow import (
    adopt_plan,
    authorize_execution,
    initialize_workflow_state,
    start_execution,
    start_task,
)
from agent_lifecycle.workflow import budget_amendment as amendment
from agent_lifecycle.workflow.budget_decisions import pause_for_budget_decision
from agent_lifecycle.workflow.events import event_log_path
from agent_lifecycle.workflow.state import load_state
from tests.accounting import test_workflow_store
from tests.accounting.test_budget_amendment_context import projection_row
from tests.accounting.test_journal import operation
from tests.accounting.test_opening_balances import history, import_data, observation
from tests.contracts.test_operator_signature import envelope, inventory, policy
from tests.workflow.helpers import (
    _bind_managed_git_fixture,
    _budget_policy,
    _initialize_git_baseline,
    _model_usage_receipt,
    _write_canonical_fixture,
)
from tests.workflow.test_authorization import _receipt
from tests.workflow.test_plan_adoption import _write_authority_bundle
from tests.workflow.test_risk_execution_gate import _risk_profile

WRITER = EvidenceRef("fixture:budget-amendment", "a" * 64)


class BudgetAmendmentTests(unittest.TestCase):
    def setup_root(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.source = _initialize_git_baseline(self.root)
        self.signature = "work/decision.signature.json"

    def setup_store(self, *, pause: bool) -> None:
        self.setup_root()
        self.journal, self.store = self._store(pause=pause)

    def setUp(self) -> None:
        self.setup_store(pause=True)
        self.delta = {"maxBillableTokens": 1050, "maxInvocations": 4}
        self.context = self.store.read_budget_amendment_context("WS-01")
        self.bound = amendment._snapshot(self.state_path, self.root, self.context, "WS-01", "proposal")
        self.subject, self.usage = amendment._subject(
            self.bound, self.context["accounting"], self.delta, "request", amendment.operator_observed_at()
        )

    def _create_native_run(self, *, pause: bool) -> None:
        self.state_path = self.root / "work/controller.json"
        initialize_workflow_state(self.state_path, package_id="package", run_id="run", package_root="..")
        manifest_path = _write_authority_bundle(self.root, kind="integrity")
        # Only the canonical plan is part of this run. Declare the four controller inputs before signing.
        (self.root / "plans/package/plan.manifest.json").unlink()
        manifest = read_json_object(manifest_path)
        signature = manifest_path.with_name("operator-freeze-signature.json")
        manifest["leadOwned"] = [
            {"path": path, "reason": "operator input"}
            for path in (
                signature.relative_to(self.root).as_posix(),
                "work/grant.json",
                "work/grant.json.operator-signature.json",
                "work/risk-profile.json",
            )
        ]
        manifest["orchestration"].update(maxTaskAttempts=3, remediationMode="ask")
        manifest["baseRevision"] = {"sha": self.source, "ref": "fixture"}
        manifest["operatorSignaturePolicy"] = policy()
        manifest["operatorSignatureAuthority"] = operator_authority_marker(manifest["operatorSignaturePolicy"])
        manifest["packageIntegrity"]["allowedUnlistedFiles"].append("operator-freeze-signature.json")
        _write_canonical_fixture(manifest_path, manifest)
        _write_canonical_fixture(signature, envelope(manifest))
        _write_canonical_fixture(
            manifest_path.with_name("plan.lock.json"), build_plan_lock_v2(manifest, repository_root=self.root)
        )
        _bind_managed_git_fixture(
            self.root,
            {"manifestPath": manifest_path.relative_to(self.root).as_posix(), "tasks": [{}]},
            manifest,
        )
        adopt_plan(
            self.state_path,
            manifest_path=manifest_path,
            operation_id="adopt",
            expected_revision=1,
            source_revision=self.source,
            reset_tasks=False,
            start_mode="approval-required",
        )
        state = load_state(self.state_path)
        now = datetime.now(UTC)
        grant = _receipt(state, issued_at=(now - timedelta(minutes=5)).isoformat())
        grant["expiresAt"] = (now + timedelta(hours=1)).isoformat()
        grant["receiptDigest"] = canonical_digest(
            {key: value for key, value in grant.items() if key != "receiptDigest"}
        )
        auth_path = "work/grant.json"
        write_json_create(self.root / auth_path, grant)
        write_json_create(
            self.root / (auth_path + ".operator-signature.json"),
            envelope(state, "authorize", operation_id="authorize", subject=grant),
        )
        authorize_execution(
            self.state_path,
            operation_id="authorize",
            expected_revision=state["stateRevision"],
            source_revision=self.source,
            receipt_path=auth_path,
            reason="synthetic authorized run",
        )
        state = load_state(self.state_path)
        start_execution(
            self.state_path,
            operation_id="start-run",
            expected_revision=state["stateRevision"],
            source_revision=self.source,
            reason="synthetic run",
        )
        self.state = load_state(self.state_path)
        if pause:
            self._pause_active_attempt(dict(billableTokens=1001, invocations=3, wallSeconds=3))
        else:
            self._start_active_attempt()

    def _start_active_attempt(self) -> dict:
        profile_path = "work/risk-profile.json"
        profile = _risk_profile(operation_id="start-attempt")
        profile.update({key: self.state[key] for key in ("planRevision", "planDigest", "sourceRevision")})
        profile["resourceCaps"]["maxReworkRounds"] = 1
        profile["profileDigest"] = canonical_digest(
            {key: value for key, value in profile.items() if key != "profileDigest"}
        )
        write_json_create(self.root / profile_path, profile)
        start_task(
            self.state_path,
            task_id="WS-01",
            operation_id="start-attempt",
            expected_revision=self.state["stateRevision"],
            source_revision=self.source,
            risk_profile_path=profile_path,
            reason="fixture attempt",
        )
        self.state = load_state(self.state_path)
        return profile["modelRoute"]

    def _pause_active_attempt(self, usage: dict) -> None:
        receipt = _model_usage_receipt(self._start_active_attempt())
        receipt.update(planDigest=self.state["planDigest"], sourceRevision=self.source)
        receipt["usage"].update(usage)
        usage_path, policy_path, decision_path = (
            "work/overrun.json",
            "work/budget-policy.json",
            "work/pending-budget.json",
        )
        write_json_create(self.root / usage_path, receipt)
        pause_policy = _budget_policy(mode="manual")
        pause_policy["allowedActions"].append("continue-same-route")
        write_json_create(self.root / policy_path, pause_policy)
        pause_for_budget_decision(
            self.state_path,
            task_id="WS-01",
            operation_id="pause-attempt",
            expected_revision=self.state["stateRevision"],
            source_revision=self.source,
            usage_receipt_path=usage_path,
            budget_policy_path=policy_path,
            decision_receipt_path=decision_path,
            reason="fixture overrun",
        )
        self.state = load_state(self.state_path)

    def projection(self, generation=1):
        log = event_log_path(self.state_path, self.state)
        events = [json.loads(line) for line in log.read_bytes().splitlines()]
        row = list(projection_row(self.state, generation))
        projection = json.loads(row[4])
        row[3] = projection["eventBundleDigest"] = canonical_digest(events)
        files = []
        for path in (self.state_path, log):
            raw = path.read_bytes()
            files.append(
                dict(
                    path=path.relative_to(self.root).as_posix(), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()
                )
            )
        ack = dict(projection, schemaVersion="agent-budget-projection-ack.v1", files=files)
        del ack["ackRef"]
        path = f"work/ack-{generation}.json"
        write_json_create(self.root / path, ack)
        projection["ackRef"] = prepared_artifact_identity(path, ack)
        row[4] = canonical(projection)
        row[6] = projection["ackRef"]["sha256"]
        return row

    def _store(self, *, pause=True):
        self._create_native_run(pause=pause)
        return self.bind_store()

    def bind_store(self):
        journal = self.enterContext(Journal(self.root / "accounting.db", WRITER))
        scope, current_policy, initial = import_data("run", unknown=())
        allocations = {"": 100}
        run_limit, task_limit = (3000, 2000)
        current_policy = replace(
            current_policy, run_cap=run_limit, task_caps={"WS-01": task_limit}, protected_closeout=allocations
        )
        prior = history(operation(name="before-gate", task=None, upper=400), 400)
        initial = replace(
            initial,
            opening=replace(initial.opening, task_spent={"WS-01": 0}, run_overhead=400),
            historical=(prior,),
            closeout_lineage=replace(initial.closeout_lineage, allocations=allocations),
        )
        outcome = journal.import_opening(scope, current_policy, initial)
        self.assertEqual(outcome.status, "IMPORTED", outcome.detail)
        binding = {
            **test_workflow_store.WorkflowSchemaTests._binding(journal),
            "budgetScopeId": "run",
            "canonicalStatePath": self.state_path.relative_to(self.root).as_posix(),
            "planDigest": self.state["planDigest"],
            "sourceRevision": self.state["sourceRevision"],
        }
        state_digest = digest(self.state)
        with journal._transaction():
            journal._db.execute(
                "INSERT INTO workflow_bindings VALUES (?,?,?)", ("run", canonical_digest(binding), canonical(binding))
            )
            journal._db.execute(
                "INSERT INTO workflow_states VALUES (?,?,?,?,?)",
                ("run", self.state["stateRevision"], state_digest, canonical(self.state), 1),
            )
            journal._db.execute(
                "INSERT INTO workflow_projection_outbox VALUES (?,?,?,?,?,?,?)",
                self.projection(),
            )
        return journal, WorkflowStore(journal, binding, canonical_digest(binding))

    def _sign(self, operation="proposal", **changes):
        signed = envelope(self.state, "budget-amendment", operation_id=operation, subject={**self.subject, **changes})
        _write_canonical_fixture(self.root / self.signature, signed)

    def _verify(self, operation="proposal"):
        return amendment.verify_budget_amendment(
            self.state_path,
            store=self.store,
            artifact_root=self.root,
            task_id="WS-01",
            operation_id=operation,
            signature_path=self.signature,
            cap_deltas=self.delta,
            reason="request",
        )

    def test_signature_is_read_only_and_preserves_unmodified_limits(self):
        self._sign()
        before = inventory(self.root), self.journal._db.total_changes
        self.assertEqual(
            self.subject["effectiveLimits"],
            dict(maxBillableTokens=1050, maxInvocations=4, maxWallSeconds=120, maxReworkRounds=1),
        )
        result = self._verify()
        self.assertEqual(result["amendmentDigest"], canonical_digest(self.subject))
        self.assertTrue(result["operatorSignature"]["signatureVerified"])
        self.assertFalse(result["nativePermissionGranted"])
        self.assertFalse(result["financialAdmission"])
        comparison = result["limitValidation"]
        self.assertEqual(comparison["previousLimits"]["status"], "FAIL")
        self.assertEqual(comparison["effectiveLimits"]["status"], "PASS")
        self.assertEqual(self._verify()["amendmentDigest"], result["amendmentDigest"])
        self.assertEqual(before, (inventory(self.root), self.journal._db.total_changes))

    def test_all_signed_limit_subsets(self):
        from itertools import combinations

        proposed = dict(maxBillableTokens=1050, maxInvocations=4, maxWallSeconds=90, maxReworkRounds=2)
        original = dict(maxBillableTokens=1000, maxInvocations=2, maxWallSeconds=120, maxReworkRounds=1)
        subsets = [dict(items) for size in range(1, 5) for items in combinations(proposed.items(), size)]
        self.assertEqual(len(subsets), 15)
        for subset in subsets:
            with self.subTest(subset=subset):
                self.delta = subset
                self.subject, self.usage = amendment._subject(
                    self.bound, self.context["accounting"], self.delta, "request", amendment.operator_observed_at()
                )
                self._sign()
                result = self._verify()
                checks = result["limitValidation"]["effectiveLimits"]["checks"]
                by_id = {check["id"]: check["limit"] for check in checks}
                self.assertEqual(by_id, {**original, **subset})
                failed = {"maxBillableTokens", "maxInvocations"} - subset.keys()
                expected = {key: "FAIL" if key in failed else "PASS" for key in original}
                self.assertEqual({check["id"]: check["status"] for check in checks}, expected)
                self.assertEqual(result["limitValidation"]["effectiveLimits"]["status"], "FAIL" if failed else "PASS")

    def test_wrong_signed_bindings(self):
        for key in self.subject:
            self._sign(**{key: "different"})
            with self.subTest(key=key), self.assertRaises(LifecycleError) as invalid:
                self._verify()
            self.assertEqual(invalid.exception.code, "operator-signature-invalid")

    def test_replay_and_other_operation(self):
        self._sign(operation="pause-attempt")
        with self.assertRaisesRegex(LifecycleError, "fresh operation"):
            self._verify("pause-attempt")
        self._sign()
        with self.assertRaises(LifecycleError) as rejected:
            self._verify("other")
        self.assertEqual(rejected.exception.code, "operator-signature-invalid")

    def test_signed_accounting_survives_reopen_without_counting_review_as_worker_usage(self):
        self._sign()
        self._verify()
        journal = self.journal
        for role in ("worker", "task_review"):
            op = replace(operation(task="WS-01", name=role), role=role)
            self.assertEqual(journal.reserve(op), "RESERVED")
            self.assertEqual(journal.claim("run", role, op.binding_digest, "claim-" + role), "CLAIM_GRANTED")
            self.assertEqual(journal.note_dispatch("run", role, WRITER), "RECORDED")
            usage = observation([op], [80], event="usage-" + role)
            self.assertEqual(journal.ingest_usage("run", usage).status, "SETTLED")
        with self.assertRaises(LifecycleError) as stale:
            self._verify()
        self.assertEqual(stale.exception.code, "operator-signature-invalid")
        context = self.store.read_budget_amendment_context("WS-01")
        accounting = context["accounting"]
        self.assertEqual(accounting["taskSpent"], 160)
        self.assertEqual(accounting["spent"], 560)
        self.assertEqual(accounting["taskReservations"], 0)
        self.subject, _ = amendment._subject(
            self.bound, accounting, self.delta, "request", amendment.operator_observed_at()
        )
        self.signature = "work/current.signature.json"
        self._sign("current")
        before = self._verify("current")
        journal.close()
        with Journal(self.root / "accounting.db", WRITER) as reopened:
            self.store = WorkflowStore(reopened, self.store._binding, self.store._binding_digest)
            self.assertEqual(self.store.read_budget_amendment_context("WS-01"), context)
            restored = self._verify("current")
            self.assertEqual(restored["amendmentDigest"], before["amendmentDigest"])
            self.assertEqual(restored["operatorSignature"], before["operatorSignature"])
            self.assertEqual(reopened.ingest_usage("run", usage).status, "ALREADY_SETTLED")
            self.assertEqual(self.store.read_budget_amendment_context("WS-01"), context)
            result = self._verify("current")
        self.assertEqual(result["amendmentDigest"], before["amendmentDigest"])
        self.assertFalse(result["nativePermissionGranted"] or result["financialAdmission"])
        effective = result["limitValidation"]["effectiveLimits"]
        self.assertEqual(effective["status"], "PASS")
        values = {check["id"]: check["value"] for check in effective["checks"]}
        self.assertEqual(values["maxBillableTokens"], 1001)
        self.assertEqual(values["maxInvocations"], 3)

    def test_accounting_content_changes_at_same_revision(self):
        self._sign()
        changed = {**self.context, "accounting": {**self.context["accounting"], "stateDigest": "0" * 64}}
        with (
            patch.object(self.store, "read_budget_amendment_context", side_effect=[self.context, changed]),
            self.assertRaisesRegex(LifecycleError, "accounting changed"),
        ):
            self._verify()

    def test_deadline_crossed_during_final_read(self):
        self._sign()
        current = self.store.require_current_budget_amendment_context
        end = datetime.fromisoformat(self.state["tasks"][0]["attemptDeadlineAt"])
        with patch.object(amendment, "operator_observed_at", return_value=amendment.operator_observed_at()) as clock:

            def delayed(*args):
                current(*args)
                clock.return_value = end.isoformat(timespec="microseconds").replace("+00:00", "Z")

            with (
                patch.object(self.store, "require_current_budget_amendment_context", delayed),
                self.assertRaisesRegex(LifecycleError, "open native clock"),
            ):
                self._verify()

    def test_invalid_limit_changes(self):
        for delta in (
            {},
            {"maxBillableTokens": True},
            {"maxWallSeconds": 121},
            {"maxReworkRounds": 3},
            {"maxInvocations": 2},
        ):
            with self.subTest(delta=delta), self.assertRaises(LifecycleError):
                amendment._subject(
                    self.bound, self.context["accounting"], delta, "request", amendment.operator_observed_at()
                )

    def test_operation_recorded_after_second_signature_check_requires_reconciliation(self):
        self._sign()
        checks = 0
        before = inventory(self.root)
        database = self.root / "accounting.db"
        changes = self.journal._db.total_changes

        def verify(*args, **kwargs):
            nonlocal checks
            proof = verify_operator_subject(*args, **kwargs)
            checks += 1
            if checks == 2:
                result = {"ok": True}
                with self.journal._transaction():
                    self.journal._db.execute(
                        "INSERT INTO workflow_transitions VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("run", "proposal", "e" * 64, 0, 1, digest(result), canonical(result), None, None, None),
                    )
                # Only the injected transaction may change the database file.
                before[database.name] = database.read_bytes()
            return proof

        with (
            patch.object(amendment, "verify_operator_subject", verify),
            self.assertRaisesRegex(JournalUnavailable, "operation already recorded") as refused,
        ):
            self._verify()
        self.assertEqual(checks, 2)
        self.assertEqual(refused.exception.write_outcome, "NOT_STARTED")
        self.assertEqual(self.journal._db.total_changes, changes + 1)
        self.assertEqual(self.store.read_budget_amendment_context("WS-01"), self.context)
        self.assertEqual(inventory(self.root), before)
        self.signature = "work/other.signature.json"
        self._sign("other")
        self.assertEqual(self._verify("other")["status"], "DATA_CANDIDATE")

    def test_accounting_advances_after_signature_check(self):
        self._sign()

        def verify(*args, **kwargs):
            proof = verify_operator_subject(*args, **kwargs)
            if not getattr(verify, "advanced", False):
                self.assertEqual(self.journal.reserve(operation(task="WS-01")), "RESERVED")
                verify.advanced = True
            return proof

        with (
            patch.object(amendment, "verify_operator_subject", verify),
            self.assertRaisesRegex(LifecycleError, "accounting changed"),
        ):
            self._verify()

    def test_deadline_expires_between_observations(self):
        self._sign()
        end = datetime.fromisoformat(self.state["tasks"][0]["attemptDeadlineAt"])
        times = [amendment.operator_observed_at(), end.isoformat(timespec="microseconds").replace("+00:00", "Z")]
        with (
            patch.object(amendment, "operator_observed_at", side_effect=times),
            self.assertRaisesRegex(LifecycleError, "open native clock"),
        ):
            self._verify()

    def test_ack_and_both_projected_files_must_still_match(self):
        self._sign()
        ack = self.root / "work/ack-1.json"
        for path in (ack, self.state_path, event_log_path(self.state_path, self.state)):
            raw = path.read_bytes()
            with self.subTest(path=path), self.assertRaises(LifecycleError):
                path.write_bytes(raw + b"\n")
                self._verify()
            path.write_bytes(raw)
        ack.unlink()
        with self.assertRaises(LifecycleError):
            self._verify()

    def test_outbox_and_ack_cannot_omit_journal_together(self):
        self._sign()
        projection = self.context["projection"]
        ack = read_json_object(self.root / projection["ackRef"]["path"])
        ack["files"].pop()
        path = "work/incomplete-ack.json"
        write_json_create(self.root / path, ack)
        projection["ackRef"] = prepared_artifact_identity(path, ack)
        with self.journal._transaction():
            self.journal._db.execute(
                "UPDATE workflow_projection_outbox SET payload=?, ack_digest=?",
                (canonical(projection), projection["ackRef"]["sha256"]),
            )
        with self.assertRaisesRegex(LifecycleError, "projection ACK does not match"):
            self._verify()

    def test_missing_plan_and_invalid_history(self):
        self._sign()
        with (
            patch.object(amendment, "_verified_inventory", return_value=({}, set())),
            self.assertRaises(LifecycleError),
        ):
            self._verify()
        journal = event_log_path(self.state_path, self.state)
        raw = journal.read_bytes()
        for data in (raw.rstrip(), b"", raw + raw.splitlines(keepends=True)[0]):
            journal.write_bytes(data)
            with self.subTest(size=len(data)), self.assertRaises(LifecycleError):
                self._verify()
            self.assertEqual(journal.read_bytes(), data)

    def test_pending_decision_must_allow_continuation(self):
        pending = read_json_object(self.root / "work/pending-budget.json")
        pending["allowedActions"] = []
        with (
            patch.object(amendment, "require_artifact_identity", return_value=pending),
            self.assertRaises(LifecycleError) as refused,
        ):
            amendment._bound_budget_evidence(self.bound, self.state["blocker"])
        self.assertEqual(refused.exception.code, "budget-action-not-allowed")

    def test_final_signature_cannot_outlive_clock_or_accounting(self):
        self._sign()
        end = datetime.fromisoformat(self.state["tasks"][0]["attemptDeadlineAt"])
        for change, error in (("time", LifecycleError), ("revision", JournalUnavailable)):
            with (
                self.subTest(change=change),
                patch.object(amendment, "operator_observed_at", return_value=amendment.operator_observed_at()) as clock,
            ):
                calls = 0

                def verify(*args, change=change, **kwargs):
                    nonlocal calls
                    proof = verify_operator_subject(*args, **kwargs)
                    calls += 1
                    if calls == 2:
                        if change == "revision":
                            self.assertEqual(self.journal.reserve(operation(task="WS-01")), "RESERVED")
                        else:
                            clock.return_value = end.isoformat(timespec="microseconds").replace("+00:00", "Z")
                    return proof

                with patch.object(amendment, "verify_operator_subject", verify), self.assertRaises(error):
                    self._verify()
                self.assertEqual(calls, 2)

    def test_final_clock_measures_from_original_start_without_changing_signed_digest(self):
        self._sign()
        start = datetime.fromisoformat(self.state["tasks"][0]["attemptStartedAt"])
        later = (
            (start + timedelta(seconds=12, microseconds=1)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        )
        now = amendment.operator_observed_at()
        with patch.object(amendment, "operator_observed_at", side_effect=[now, now, later]):
            result = self._verify()
        self.assertEqual(result["amendmentDigest"], canonical_digest(self.subject))
        for check in result["limitValidation"].values():
            self.assertEqual(check["checks"][2]["value"], 13)

    def test_receipt_change_between_passes_is_rejected(self):
        self._sign()

        def change(*args, **kwargs):
            proof = verify_operator_subject(*args, **kwargs)
            path = self.root / self.subject["usageReceipt"]["path"]
            receipt = read_json_object(path)
            receipt["usage"]["invocations"] = 1
            _write_canonical_fixture(path, receipt)
            return proof

        with patch.object(amendment, "verify_operator_subject", change), self.assertRaises(LifecycleError) as refused:
            self._verify()
        self.assertEqual(refused.exception.code, "archived-artifact-changed")

    def test_cumulative_or_inconsistent_usage_does_not_silently_replace_pause(self):
        task = self.bound.task
        receipt = read_json_object(self.root / self.subject["usageReceipt"]["path"])
        for changed in (
            {"usageIterations": [{}]},
            {"budgetDecision": {**task["budgetDecision"], "usageValidation": {}}},
        ):
            with self.subTest(field=next(iter(changed))), self.assertRaises(LifecycleError):
                altered = {**task, **changed}
                amendment._require_route_overrun(self.state, altered, receipt, altered["budgetDecision"])
