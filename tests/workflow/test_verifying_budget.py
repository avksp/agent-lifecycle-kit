"""Budget evidence after native result submission, before acceptance."""

import unittest

from agent_lifecycle.contracts import LifecycleError, canonical_digest, write_json_create
from agent_lifecycle.workflow import budget_amendment as amendment
from agent_lifecycle.workflow import commit_task_result
from agent_lifecycle.workflow.artifacts import artifact_path
from tests.workflow import test_budget_amendment as fixture
from tests.workflow.helpers import _fresh_result, _model_usage_receipt


class VerifyingBudgetTests(unittest.TestCase):
    def setUp(self):
        c = self.case = fixture.BudgetAmendmentTests()
        self.addCleanup(c.doCleanups)
        c.setup_root()
        c._create_native_run(pause=False)
        task = c.state["tasks"][0]
        path = artifact_path(task, "result", task["attempt"])
        result = _fresh_result(c.root, c.state_path, attempt=1)
        result["taskPacketHash"] = task["packet"]["sha256"]
        usage = _model_usage_receipt(task["attemptModelRoute"])
        usage.update(planDigest=c.state["planDigest"], sourceRevision=c.source)
        usage["usage"].update(billableTokens=1001, invocations=1, wallSeconds=3)
        write_json_create(c.root / path, result)
        write_json_create(c.root / "work/usage.json", usage)
        commit_task_result(
            c.state_path,
            task_id="WS-01",
            operation_id="submit",
            expected_revision=c.state["stateRevision"],
            source_revision=c.source,
            result_path=path,
            model_usage_receipt_path="work/usage.json",
            reason="submitted",
        )
        c.state = amendment.load_state(c.state_path)
        self.task = c.state["tasks"][0]
        self.assertEqual(self.task["status"], "VERIFYING")
        self.result_hash = canonical_digest(result)
        self.usage_hash = canonical_digest(usage)
        c.journal, c.store = c.bind_store()

    def inspect(self, **kwargs):
        c = self.case
        before = fixture.inventory(c.root), c.journal._db.total_changes
        try:
            return amendment.inspect_running_budget(
                c.state_path, store=c.store, artifact_root=c.root, task_id="WS-01", operation_id="inspect", **kwargs
            )
        finally:
            self.assertEqual(before, (fixture.inventory(c.root), c.journal._db.total_changes))

    def test_submitted_result_and_consumption_remain_bound_on_overrun(self):
        report = self.inspect()
        self.assertEqual(report["stage"], "VERIFYING")
        self.assertEqual(report["resultDigest"], self.result_hash)
        self.assertEqual(report["usageReceiptDigest"], self.usage_hash)
        self.assertEqual(report["knownUsageBounds"]["billableTokens"], 1001)
        self.assertTrue(report["routeBudgetExceeded"])
        self.assertEqual(report["status"], "DATA_CANDIDATE")
        self.assertFalse(report["nativePermissionGranted"] or report["financialAdmission"])
        with self.assertRaises(LifecycleError):
            self.inspect(usage_identity=self.task["modelUsageReceipt"])

    def test_changed_submission_artifacts_are_rejected(self):
        for key in ("result", "modelUsageReceipt"):
            path = self.case.root / self.task[key]["path"]
            data = path.read_bytes()
            path.write_bytes(data + b" ")
            with self.subTest(key=key), self.assertRaises(LifecycleError):
                self.inspect()
            path.write_bytes(data)

    def test_submission_event_must_match_the_current_task(self):
        c = self.case
        events = amendment._journal(c.state_path, c.state)
        start, submit = events["start-attempt"], events["submit"]
        observed = amendment.operator_observed_at()
        other = dict(submit, payload=dict(submit["payload"], attempt=2))
        for task, history in (
            (self.task, {}),
            (self.task, {"submit": other}),
            (self.task, {"submit": submit, "again": submit}),
            (dict(self.task, status="RUNNING"), events),
        ):
            with self.assertRaises(LifecycleError):
                amendment._submission_event(
                    amendment._AmendmentAuthority(c.root, c.state, task, history), start, observed
                )

    def test_comparison_preserves_submitted_overrun_and_result(self):
        before = self.inspect()
        report = self.inspect(expected_basis_digest=before["basisDigest"], proposed_limits={"maxBillableTokens": 1100})
        self.assertEqual(report["stage"], "VERIFYING")
        self.assertEqual(report["resultDigest"], self.result_hash)
        self.assertEqual(report["usageReceiptDigest"], self.usage_hash)
        self.assertEqual(report["limitValidation"]["status"], "FAIL")
        self.assertEqual(report["proposedLimitValidation"]["status"], "PASS")
        self.assertTrue(report["routeBudgetExceeded"])
        self.assertFalse(report["financialAdmission"] or report["nativePermissionGranted"])
