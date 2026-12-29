"""Read-only inspection of paused and resumed attempts. Prior application and ACK are fixture data."""

import unittest
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import patch

from agent_lifecycle.accounting.contracts import canonical, digest
from agent_lifecycle.accounting.journal import Journal, JournalUnavailable
from agent_lifecycle.accounting.workflow_state_store import WorkflowStore
from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object
from agent_lifecycle.contracts.persistence import prepared_artifact_identity
from agent_lifecycle.contracts.workflow_state_schemas import COMMITTED_RESULT_V1, PROJECTION_STATUS_V1
from agent_lifecycle.workflow import budget_amendment as amendment
from agent_lifecycle.workflow.budget_amendment_history import _pairs
from tests.workflow import test_budget_amendment as fixture
from tests.workflow.helpers import _write_canonical_fixture


class AmendmentHistoryTests(unittest.TestCase):
    def setUp(self):
        c = self.case = fixture.BudgetAmendmentTests()
        self.addCleanup(c.doCleanups)
        c.setUp()

    def artifact(self, name, data):
        path = f"work/{name}.json"
        _write_canonical_fixture(self.case.root / path, data)
        return prepared_artifact_identity(path, data)

    def next_pause(self, *, ack=True, wrong_parent=False, running=False):
        c = self.case
        before = c.state["stateRevision"]
        op, following = ("proposal", "second") if before == 6 else ("second", "third")
        limit = c.subject["effectiveLimits"]["maxBillableTokens"]
        if wrong_parent:
            c.subject["lineage"]["previous"] = {"operationId": "absent"}
        c._sign(op)
        proof = fixture.verify_operator_subject(
            c.state,
            "budget-amendment",
            root=c.root,
            signature_path=c.signature,
            observed_at=amendment.operator_observed_at(),
            operation_id=op,
            subject=c.subject,
        )
        pending = read_json_object(c.root / c.subject["pendingDecision"]["path"])
        applied = self.artifact(
            f"{op}-applied",
            dict(pending, expectedWorkflowRevision=before + 1, selectedAction="continue-same-route", capDeltas=c.delta),
        )
        event = dict(
            next(reversed(c.bound.events.values())),
            eventType="budget-decision-applied",
            operationId=op,
            stateRevision=before + 1,
            recordedAt=amendment.operator_observed_at(),
            payload=dict(taskId="WS-01", attempt=1, action="continue-same-route", decisionReceipt=applied),
        )
        record = self.artifact(
            f"{op}-prior", dict(subject=c.subject, signature=proof["artifact"], eventDigest=canonical_digest(event))
        )
        task = c.state["tasks"][0]
        task["budgetDecisionApplied"] = dict(
            applied, selectedAction="continue-same-route", pendingDecisionReceipt=c.subject["pendingDecision"]
        )
        if running:
            c.state.update(phase="RUNNING", blocker=None)
            task.pop("blocker")
            events = [event]
        else:
            events = [event, self.make_pause(pending, following, limit, task, before, event)]
        with amendment.event_log_path(c.state_path, c.state).open("a", encoding="utf-8", newline="\n") as stream:
            for item in events:
                c.state["operationLedger"][item["operationId"]] = {
                    k: item[k] for k in ("eventType", "stateRevision", "recordedAt")
                }
                stream.write(canonical(item) + "\n")
        c.state["stateRevision"] = events[-1]["stateRevision"]
        _write_canonical_fixture(c.state_path, c.state)
        self.seed_transition(record, ack, op, before)
        c.signature = f"work/{following}.signature.json"
        c.delta = {"maxBillableTokens": limit + 50}
        c.context = c.store.read_budget_amendment_context("WS-01")
        c.bound = amendment._snapshot(c.state_path, c.root, c.context, "WS-01", following)

    def make_pause(self, pending, following, limit, task, before, event):
        c = self.case
        usage = read_json_object(c.root / pending["usageReceipt"]["path"])
        usage["usage"]["billableTokens"] = limit + 1
        usage_ref = self.artifact(f"{following}-usage", usage)
        next_ref = self.artifact(
            f"{following}-pause",
            dict(
                pending,
                expectedWorkflowRevision=before + 2,
                usageReceipt=usage_ref,
                usageReceiptDigest=canonical_digest(usage),
            ),
        )
        route = dict(task["attemptModelRoute"], maxBillableTokens=limit)
        validation = amendment.validate_task_model_usage_receipt(
            c.state, dict(task, attemptModelRoute=route), usage, fail_on_invalid=False
        )
        task["budgetDecision"].update(next_ref, usageReceipt=usage_ref, usageValidation=validation)
        for blocker in (task["blocker"], c.state["blocker"]):
            blocker.update(decisionReceipt=next_ref, decisionReceiptTarget=next_ref["path"])
        return dict(
            event,
            eventType="budget-decision-required",
            operationId=f"pause-{following}",
            stateRevision=before + 2,
            recordedAt=amendment.operator_observed_at(),
            payload=dict(taskId="WS-01", attempt=1, decisionReceipt=next_ref),
        )

    def seed_transition(self, record, ack, op, before):
        generation = before - 4
        c = self.case
        shared = dict(runId="run", stateDigest="c" * 64, eventBundleDigest="d" * 64, committedProofEnvelopeRef=None)
        current = c.state["stateRevision"] == before + 1
        if current:
            row = c.projection(generation)
            shared.update(stateDigest=row[2], eventBundleDigest=row[3])
        result = dict(
            shared,
            schemaVersion=COMMITTED_RESULT_V1,
            operationId=op,
            requestDigest="b" * 64,
            beforeRevision=before,
            afterRevision=before + 1,
            projectionGeneration=generation,
            semanticResultRef=record,
            closingWindowId=None,
            policyEventId=None,
            authorityDecisionRef=None,
            resourcePolicyEffectRef=None,
            deadlineDecisionRef=None,
            clockObservationRef=None,
        )
        result["resultDigest"] = canonical_digest(result)
        status = "ACK" if ack else "PENDING"
        ref = dict(path="ack.json", sha256="a" * 64, bytes=10) if ack else None
        projection = dict(
            shared,
            schemaVersion=PROJECTION_STATUS_V1,
            workflowRevision=before + 1,
            generation=generation,
            status=status,
            ackRef=ref,
        )
        db = c.journal._db
        with c.journal._transaction():
            db.execute(
                "INSERT INTO workflow_transitions VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("run", op, "b" * 64, before, before + 1, digest(result), canonical(result), None, None, None),
            )
            db.execute(
                "INSERT INTO workflow_projection_outbox VALUES(?,?,?,?,?,?,?)",
                row
                if current
                else ("run", generation, "c" * 64, "d" * 64, canonical(projection), status, ref and ref["sha256"]),
            )
            db.execute(
                "UPDATE workflow_states SET revision=?,state_json=?,state_digest=?,projection_generation=? WHERE run_id='run'",
                (
                    c.state["stateRevision"],
                    canonical(c.state),
                    digest(c.state),
                    generation if current else generation + 1,
                ),
            )
            if not current:
                db.execute("INSERT INTO workflow_projection_outbox VALUES(?,?,?,?,?,?,?)", c.projection(generation + 1))

    def running(self, ref=None, **proposal):
        c = self.case
        return amendment.inspect_running_budget(
            c.state_path,
            store=c.store,
            artifact_root=c.root,
            task_id="WS-01",
            operation_id="inspect",
            usage_identity=ref,
            **proposal,
        )

    def test_current_cumulative_receipt_uses_acknowledged_limits(self):
        self.next_pause()
        c = self.case
        c.subject = self.proposal()
        self.next_pause(running=True)
        receipt = read_json_object(c.root / "work/second-usage.json")
        for tokens, calls, expected, pause in [
            (1100, 4, "PASS", False),
            (1101, 4, "FAIL", True),
            (1100, 5, "FAIL", False),
            (None, None, "UNAVAILABLE", False),
        ]:
            receipt["usage"].update(billableTokens=tokens, invocations=calls)
            ref = self.artifact(f"current-{tokens}-{calls}", receipt)
            before = fixture.inventory(c.root), c.journal._db.total_changes
            with self.subTest(tokens=tokens, calls=calls):
                report = self.running(ref)
                self.assertEqual(report["usageReceiptDigest"], ref["sha256"])
                self.assertEqual(report["limitValidation"]["status"], expected)
                self.assertEqual(report["routeBudgetExceeded"], pause)
                self.assertEqual(report["knownUsageBounds"]["billableTokens"], tokens if tokens is not None else 1051)
                self.assertEqual(report["knownUsageBounds"]["invocations"], calls if calls is not None else 3)
                self.assertEqual(report["receiptComparison"][0]["value"], tokens)
                self.assertEqual(report["receiptComparison"][0]["status"], report["receiptComparison"][1]["status"])
                self.assertFalse(report["nativePermissionGranted"] or report["financialAdmission"])
                self.assertEqual(before, (fixture.inventory(c.root), c.journal._db.total_changes))

    def test_unknown_tokens_do_not_clear_a_proven_overrun(self):
        self.next_pause()
        c = self.case
        c.delta = {"maxInvocations": 5}
        c.subject = self.proposal()
        self.next_pause(running=True)
        receipt = read_json_object(c.root / "work/second-usage.json")
        receipt["usage"]["billableTokens"] = None
        report = self.running(self.artifact("unknown", receipt))
        self.assertEqual(report["knownUsageBounds"]["billableTokens"], 1051)
        self.assertEqual(report["effectiveLimits"]["maxBillableTokens"], 1050)
        self.assertEqual(report["receiptComparison"][0]["status"], "UNAVAILABLE")
        self.assertEqual(report["limitValidation"]["status"], "FAIL")
        self.assertTrue(report["routeBudgetExceeded"])

    def test_current_receipt_cannot_reset_counters_or_change_attempt(self):
        self.next_pause(running=True)
        c = self.case
        original = read_json_object(c.root / "work/overrun.json")
        for i, changes in enumerate(
            [
                dict(attempt=True),
                dict(operationId="other"),
                dict(taskId="WS-02"),
                dict(usage=dict(original["usage"], billableTokens=1000)),
                dict(usage=dict(original["usage"], invocations=2)),
                dict(usage=dict(original["usage"], wallSeconds=1)),
            ]
        ):
            with self.subTest(changes=changes), self.assertRaises(LifecycleError):
                self.running(self.artifact(f"wrong-{i}", dict(original, **changes)))

    def test_unpinned_writers_cannot_use_original_caps_after_amendment(self):
        from agent_lifecycle.workflow.task_transitions import commit_task_result

        self.next_pause(running=True)
        c = self.case
        before = fixture.inventory(c.root), c.journal._db.total_changes
        args = dict(
            task_id="WS-01",
            operation_id="next",
            expected_revision=c.state["stateRevision"],
            source_revision=c.source,
            reason="check",
        )
        with self.assertRaisesRegex(LifecycleError, "pinned"):
            fixture.pause_for_budget_decision(
                c.state_path,
                **args,
                usage_receipt_path="work/overrun.json",
                budget_policy_path="work/budget-policy.json",
                decision_receipt_path="work/extra.json",
            )
        with self.assertRaisesRegex(LifecycleError, "pinned"):
            commit_task_result(
                c.state_path, **args, result_path="work/result.json", model_usage_receipt_path="work/overrun.json"
            )
        self.assertEqual(before, (fixture.inventory(c.root), c.journal._db.total_changes))

    def test_running_after_reopen_uses_both_decisions_without_grant(self):
        c = self.case
        self.next_pause()
        c.subject = self.proposal()
        self.next_pause(running=True)
        c.journal.close()
        with Journal(c.root / "accounting.db", fixture.WRITER) as journal:
            c.store = WorkflowStore(journal, c.store._binding, c.store._binding_digest)
            before = fixture.inventory(c.root), journal._db.total_changes
            report = self.running()
            self.assertEqual(
                report["effectiveLimits"],
                dict(maxBillableTokens=1100, maxInvocations=4, maxWallSeconds=120, maxReworkRounds=1),
            )
            self.assertEqual(report["limitValidation"]["status"], "PASS")
            self.assertEqual(report["lineage"]["previous"]["operationId"], "second")
            self.assertEqual(
                report["receiptComparison"][0],
                dict(id="route-max-billable-tokens", limit=1100, value=1051, status="PASS"),
            )
            self.assertFalse(report["nativePermissionGranted"] or report["financialAdmission"])
            self.assertEqual(before, (fixture.inventory(c.root), journal._db.total_changes))

    def test_comparison_preserves_previous_signed_limits_and_known_usage(self):
        self.next_pause(running=True)
        receipt = read_json_object(self.case.root / "work/overrun.json")
        receipt["usage"].update(billableTokens=None, invocations=None)
        ref = self.artifact("subscription", receipt)
        current = self.running(ref)
        report = self.running(ref, expected_basis_digest=current["basisDigest"], proposed_limits={"maxInvocations": 2})
        self.assertEqual(report["proposedLimits"]["maxBillableTokens"], 1050)
        self.assertEqual(report["knownUsageBounds"]["invocations"], 3)
        self.assertEqual(report["limitValidation"]["status"], "UNAVAILABLE")
        self.assertEqual(report["proposedLimitValidation"]["status"], "FAIL")

    def test_running_inspection_requires_completed_history(self):
        with self.assertRaises(LifecycleError):
            self.running()
        self.next_pause(running=True)
        self.assertEqual(self.running()["effectiveLimits"]["maxBillableTokens"], 1050)
        (self.case.root / "work/proposal-prior.json").unlink()
        with self.assertRaises(LifecycleError):
            self.running()

    def proposal(self):
        c = self.case
        return amendment._subject(
            c.bound, c.context["accounting"], c.delta, "request", amendment.operator_observed_at(), store=c.store
        )[0]

    def test_running_pairs_require_an_applied_decision_and_no_new_pause(self):
        self.next_pause()
        events = self.case.bound.events
        start = events["start-attempt"]
        task = self.case.bound.task
        for sample in ({}, events):
            with self.assertRaises(LifecycleError):
                _pairs(sample, start, task, running=True)
        completed = dict(events)
        completed.popitem()
        completed["other"] = dict(events["proposal"], stateRevision=8, payload={"taskId": "WS-02"})
        self.assertEqual(_pairs(completed, start, task, running=True), [(events["pause-attempt"], events["proposal"])])

    def test_running_future_application_cannot_hide_behind_another_task(self):
        self.next_pause(running=True)
        bound = deepcopy(self.case.bound)
        events = bound.events
        start = events["start-attempt"]
        base = datetime.fromisoformat(events["proposal"]["recordedAt"])

        def stamp(seconds):
            return (base + timedelta(seconds=seconds)).isoformat(timespec="microseconds").replace("+00:00", "Z")

        events["other"] = dict(events["proposal"], stateRevision=8, payload={"taskId": "WS-02"}, recordedAt=stamp(3))
        events["proposal"]["recordedAt"] = stamp(5)
        with self.assertRaisesRegex(LifecycleError, "chronology"):
            amendment._check_original_clock(bound, start, events["other"], stamp(4))
        events["proposal"]["recordedAt"] = stamp(2)
        events["pause-attempt"]["recordedAt"] = stamp(3)
        with self.assertRaisesRegex(LifecycleError, "chronology"):
            amendment._check_original_clock(bound, start, events["other"], stamp(4))

    def test_running_missing_projection_has_no_fallback(self):
        self.next_pause(running=True)
        c = self.case
        (c.root / c.context["projection"]["ackRef"]["path"]).unlink()
        before = fixture.inventory(c.root), c.journal._db.total_changes
        with self.assertRaises(LifecycleError):
            self.running()
        self.assertEqual(before, (fixture.inventory(c.root), c.journal._db.total_changes))

    def test_reopened_proposal_preserves_first_limits(self):
        c = self.case
        self.next_pause()
        c.subject = self.proposal()
        self.assertEqual(c.subject["previousLimits"]["maxBillableTokens"], 1050)
        self.assertEqual(
            c.subject["effectiveLimits"],
            dict(maxBillableTokens=1100, maxInvocations=4, maxWallSeconds=120, maxReworkRounds=1),
        )
        self.assertEqual(c.subject["lineage"]["previous"]["revision"], 7)
        c._sign("second")
        c.journal.close()
        with Journal(c.root / "accounting.db", fixture.WRITER) as journal:
            c.store = WorkflowStore(journal, c.store._binding, c.store._binding_digest)
            before = fixture.inventory(c.root), journal._db.total_changes
            verified = c._verify("second")
            self.assertEqual(verified["limitValidation"]["effectiveLimits"]["status"], "PASS")
            self.assertFalse(verified["nativePermissionGranted"] or verified["financialAdmission"])
            self.assertEqual(before, (fixture.inventory(c.root), journal._db.total_changes))
            with self.assertRaises(JournalUnavailable):
                c.store.read_budget_amendment_result("proposal", "0" * 64)

    def test_signed_comparison_uses_the_same_limits_for_route_and_risk(self):
        c = self.case
        self.next_pause()
        original = deepcopy(c.state)
        c.subject = self.proposal()
        c._sign("second")
        comparison = c._verify("second")["receiptComparison"]
        for key, limit, status in (("previousLimits", 1050, "FAIL"), ("effectiveLimits", 1100, "PASS")):
            checks = {check["id"]: check for check in comparison[key]}
            for name in ("route-max-billable-tokens", "risk-cap-billableTokens"):
                self.assertEqual(checks[name], dict(id=name, limit=limit, value=1051, status=status))
            self.assertEqual(checks["risk-cap-invocations"]["limit"], 4)
            self.assertEqual(checks["risk-cap-invocations"]["status"], "PASS")
        self.assertEqual(c.state, original)
        self.assertEqual(amendment.load_state(c.state_path), original)

    def test_comparison_uses_attempt_strategy_without_plan_fallback(self):
        c = self.case
        task = c.bound.task
        strategy = dict(task["attemptRiskExecutionProfile"])
        state = dict(task, attemptExecutionStrategy=strategy, riskExecutionProfile={"resourceCaps": {}})
        del state["attemptRiskExecutionProfile"]
        receipt = read_json_object(c.root / c.subject["usageReceipt"]["path"])
        receipt["usage"].update(invocations=None, wallSeconds=None)
        limits = amendment.AttemptLimits.from_dict(c.subject["effectiveLimits"])
        view = amendment._comparison_task(state, limits)
        risk = amendment.validate_attempt_risk_usage(view, receipt)
        self.assertEqual([item["status"] for item in risk["checks"]], ["PASS", "UNAVAILABLE", "UNAVAILABLE"])
        self.assertEqual(strategy["resourceCaps"]["maxInvocations"], 2)

    def test_third_proposal_keeps_both_predecessors(self):
        c = self.case
        self.next_pause()
        c.delta["maxReworkRounds"] = 2
        c.subject = self.proposal()
        self.next_pause()
        c.subject = self.proposal()
        self.assertEqual(c.subject["lineage"]["previous"]["operationId"], "second")
        self.assertEqual(
            c.subject["previousLimits"],
            dict(maxBillableTokens=1100, maxInvocations=4, maxWallSeconds=120, maxReworkRounds=2),
        )
        self.assertEqual(c.subject["effectiveLimits"], dict(c.subject["previousLimits"], maxBillableTokens=1150))
        c._sign("third")
        self.assertEqual(c._verify("third")["amendmentDigest"], canonical_digest(c.subject))

    def test_second_decision_with_different_signed_parent(self):
        self.next_pause()
        self.case.subject = self.proposal()
        self.case.subject["lineage"]["previous"]["resultDigest"] = "0" * 64
        self.next_pause()
        with self.assertRaisesRegex(LifecycleError, "attempt history"):
            self.proposal()

    def test_signed_prior_deadline_must_match_attempt(self):
        self.case.subject["deadlineAt"] = "2099-01-01T00:00:00.000000Z"
        self.next_pause()
        with self.assertRaisesRegex(LifecycleError, "attempt history"):
            self.proposal()

    def test_prior_usage_file_must_survive_second_pause(self):
        self.next_pause()
        (self.case.root / "work/overrun.json").unlink()
        with self.assertRaises(LifecycleError):
            self.proposal()

    def test_pending_prior_result(self):
        self.next_pause(ack=False)
        with self.assertRaisesRegex(LifecycleError, "acknowledged"):
            self.proposal()

    def test_signed_but_missing_parent(self):
        self.next_pause(wrong_parent=True)
        with self.assertRaisesRegex(LifecycleError, "attempt history"):
            self.proposal()

    def test_missing_pause_or_wrong_attempt(self):
        self.next_pause()
        c = self.case
        for key in ("attempt", "missing"):
            events = deepcopy(c.bound.events)
            if key == "attempt":
                events["proposal"]["payload"]["attempt"] = 2
            else:
                del events["pause-attempt"]
            with self.subTest(key=key), self.assertRaises(LifecycleError):
                _pairs(events, events["start-attempt"], c.bound.task)

    def test_old_subject_is_not_a_linked_decision(self):
        c = self.case
        del c.subject["lineage"]
        c._sign(schemaVersion="agent-active-budget-amendment.v1")
        with self.assertRaises(LifecycleError):
            c._verify()


class InitialRunningBudgetTests(unittest.TestCase):
    def setUp(self):
        c = self.case = fixture.BudgetAmendmentTests()
        self.addCleanup(c.doCleanups)
        c.setup_store(pause=False)
        self.task = c.state["tasks"][0]

    def inspect(self, ref=None, **proposal):
        c = self.case
        before = fixture.inventory(c.root), c.journal._db.total_changes
        try:
            return amendment.inspect_running_budget(
                c.state_path,
                store=c.store,
                artifact_root=c.root,
                task_id="WS-01",
                operation_id="inspect",
                usage_identity=ref,
                **proposal,
            )
        finally:
            self.assertEqual(before, (fixture.inventory(c.root), c.journal._db.total_changes))

    def receipt(self, tokens=700, attempt=1):
        c = self.case
        receipt = fixture._model_usage_receipt(self.task["attemptModelRoute"])
        receipt.update(planDigest=c.state["planDigest"], sourceRevision=c.source, attempt=attempt)
        receipt["usage"].update(billableTokens=tokens, invocations=1, wallSeconds=3)
        path = f"work/usage-{tokens}-{attempt}.json"
        _write_canonical_fixture(c.root / path, receipt)
        return prepared_artifact_identity(path, receipt)

    def test_first_observation_keeps_the_original_limits(self):
        for tokens, expected in [(700, "PASS"), (1001, "FAIL"), (None, "UNAVAILABLE")]:
            with self.subTest(tokens=tokens):
                report = self.inspect(self.receipt(tokens))
                self.assertEqual(report["status"], "DATA_CANDIDATE")
                self.assertIsNone(report["lineage"]["previous"])
                self.assertEqual(report["effectiveLimits"]["maxBillableTokens"], 1000)
                self.assertEqual(report["knownUsageBounds"].get("billableTokens"), tokens)
                self.assertEqual(report["limitValidation"]["status"], expected)
                self.assertEqual(report["routeBudgetExceeded"], tokens == 1001)
                self.assertFalse(report["nativePermissionGranted"] or report["financialAdmission"])

    def test_initial_inspection_requires_current_receipt_and_complete_projection(self):
        with self.assertRaises(LifecycleError):
            self.inspect()
        with self.assertRaises(LifecycleError):
            self.inspect(self.receipt(attempt=2))
        c = self.case
        journal = amendment.event_log_path(c.state_path, c.state)
        journal.write_bytes(journal.read_bytes().splitlines(keepends=True)[0])
        with self.assertRaises(LifecycleError):
            self.inspect(self.receipt())

    def test_no_pairs_requires_the_native_start_and_absent_decision_fields(self):
        c = self.case
        events = amendment._journal(c.state_path, c.state)
        start = events["start-attempt"]
        self.assertEqual(_pairs(events, start, self.task, running=True), [])
        with self.assertRaises(LifecycleError):
            _pairs({}, start, self.task, running=True)
        for key in ("budgetDecision", "budgetDecisionApplied"):
            for value in (None, {"path": "prior.json"}):
                with self.subTest(key=key, value=value), self.assertRaises(LifecycleError):
                    _pairs(events, start, {**self.task, key: value}, running=True)

    def test_compare_same_observation_without_amending_or_resetting_limits(self):
        ref = self.receipt(1001)
        current = self.inspect(ref)
        changes = {"maxBillableTokens": 1050, "maxReworkRounds": 2}
        result = self.inspect(ref, expected_basis_digest=current["basisDigest"], proposed_limits=changes)
        self.assertEqual(result["effectiveLimits"], current["effectiveLimits"])
        self.assertEqual(result["proposedLimits"], {**current["effectiveLimits"], **changes})
        self.assertTrue(result["routeBudgetExceeded"])
        self.assertEqual(result["limitValidation"]["status"], "FAIL")
        self.assertEqual(result["proposedLimitValidation"]["status"], "PASS")
        self.assertEqual(
            [row["value"] for row in result["limitValidation"]["checks"]],
            [row["value"] for row in result["proposedLimitValidation"]["checks"]],
        )
        self.assertFalse(result["nativePermissionGranted"] or result["financialAdmission"])
        self.assertEqual(self.inspect(ref)["basisDigest"], current["basisDigest"])

    def test_changed_usage_or_new_reservation_invalidates_comparison(self):
        ref = self.receipt()
        proposal = dict(expected_basis_digest=self.inspect(ref)["basisDigest"], proposed_limits={"maxInvocations": 5})
        with self.assertRaises(LifecycleError):
            self.inspect(self.receipt(701), **proposal)
        self.assertEqual(self.case.journal.reserve(fixture.operation(task="WS-01")), "RESERVED")
        with self.assertRaises(LifecycleError):
            self.inspect(ref, **proposal)

    def test_unknown_measurement_and_original_hard_bounds(self):
        ref = self.receipt(None)
        basis = self.inspect(ref)["basisDigest"]
        result = self.inspect(ref, expected_basis_digest=basis, proposed_limits={"maxBillableTokens": 1020})
        self.assertEqual(result["proposedLimitValidation"]["status"], "UNAVAILABLE")
        self.assertNotIn("billableTokens", result["knownUsageBounds"])
        for changes in (
            None,
            {},
            {"maxBillableTokens": 1000},
            {"maxInvocations": True},
            {"maxWallSeconds": 99999999},
            {"maxReworkRounds": 3},
            {"attempt": 2},
        ):
            with self.subTest(changes=changes), self.assertRaises(LifecycleError):
                self.inspect(ref, expected_basis_digest=basis, proposed_limits=changes)
        with self.assertRaises(LifecycleError):
            self.inspect(ref, proposed_limits={"maxInvocations": 4})

    def test_proposal_uses_original_start_and_one_final_observation(self):
        ref = self.receipt()
        basis = self.inspect(ref)["basisDigest"]
        start = datetime.fromisoformat(self.task["attemptStartedAt"])
        times = [
            (start + timedelta(seconds=s)).isoformat(timespec="microseconds").replace("+00:00", "Z") for s in (30, 40)
        ]
        with patch.object(amendment, "operator_observed_at", side_effect=times):
            report = self.inspect(ref, expected_basis_digest=basis, proposed_limits={"maxWallSeconds": 35})
        for name, status in (("limitValidation", "PASS"), ("proposedLimitValidation", "FAIL")):
            check = next(row for row in report[name]["checks"] if row["id"] == "maxWallSeconds")
            self.assertEqual((check["value"], check["status"]), (40, status))
