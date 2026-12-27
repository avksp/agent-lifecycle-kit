from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from agent_lifecycle.contracts import LifecycleError  # noqa: E402
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3, WORKFLOW_STATE_V7  # noqa: E402
from agent_lifecycle.workflow.budget_decisions import _apply_action  # noqa: E402

try:
    from .helpers import *  # noqa: F401,F403,E402
except ImportError:
    from helpers import *  # noqa: F401,F403,E402

class WorkflowBudgetDecisionTests(unittest.TestCase):
    def test_budget_overrun_pauses_for_manual_decision_and_writes_receipt(self) -> None:
        # NEG-R04-04 Budget Overrun Accepted
        # NEG-R04-05 Manual Mode Starts Invocation Before Operator Decision
        # NEG-R04-10 Decision Receipt Lineage Drift
        for schema_version, expected_status in (
            (WORKFLOW_STATE_V3, "WAITING_FOR_BUDGET_DECISION"),
            (WORKFLOW_STATE_V7, "RUNNING"),
        ):
            with self.subTest(schema_version=schema_version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", schema_version=schema_version)
                route = _model_route()
                _set_task_model_route(state_path, route)
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-op",
                    expected_revision=1,
                    source_revision="source",
                    reason="launch",
                )
                usage_path = "work/WS-01/attempt-1/model-usage-receipt.json"
                receipt = _model_usage_receipt(route)
                receipt["usage"]["billableTokens"] = route["maxBillableTokens"] + 1
                write_json_create(root / usage_path, receipt)
                policy_path = "budget-policy.json"
                write_json_create(root / policy_path, _budget_policy(mode="manual"))

                payload = pause_for_budget_decision(
                    state_path,
                    task_id="WS-01",
                    operation_id="budget-op",
                    expected_revision=2,
                    source_revision="source",
                    usage_receipt_path=usage_path,
                    budget_policy_path=policy_path,
                    decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
                    reason="budget overrun",
                )

                self.assertEqual(payload["phase"], "WAITING_FOR_BUDGET_DECISION")
                self.assertEqual(payload["nextAction"]["type"], "record-budget-decision")
                task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
                stored = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(stored["schemaVersion"], schema_version)
                self.assertEqual(task["status"], expected_status)
                self.assertEqual(stored["tasks"][0]["status"], expected_status)
                blocker = stored["blocker"]
                self.assertEqual(blocker["code"], "BUDGET_DECISION_REQUIRED")
                self.assertEqual((blocker["scope"], blocker["recoveryRoute"]), ("task", "budget-decision"))
                self.assertEqual((blocker["taskId"], blocker["attempt"]), ("WS-01", 1))
                self.assertEqual(stored["tasks"][0]["blocker"], blocker)
                decision = json.loads((root / "work/WS-01/attempt-1/budget-decision.json").read_text(encoding="utf-8"))
                self.assertEqual(decision["schemaVersion"], "agent-lifecycle-budget-decision-receipt.v1")
                self.assertEqual(decision["selectedAction"], "await-operator")
                self.assertEqual(decision["priorRouteDecisionDigest"], route["decisionDigest"])
                self.assertEqual(decision["usageReceiptDigest"], canonical_digest(receipt))

    def test_unavailable_auto_action_refuses_before_recording_a_pause(self) -> None:
        for version in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            for critical, forbid, code in (
                (False, True, "budget-cap-enforcement-unavailable"),
                (True, True, "budget-cap-enforcement-unavailable"),
                (True, False, "budget-critical-downgrade"),
            ):
                with self.subTest(v=version, critical=critical, forbid=forbid), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    state = _write_state(root, phase="RUNNING", schema_version=version)
                    route = _model_route()
                    policy = _budget_policy(mode="auto")
                    policy["forbidDowngradeForCriticalReview"] = forbid
                    policy["allowedActions"] = ["reroute-cheaper", "continue-same-route", "abort"]
                    if critical:
                        route.update(criticalReview=True, modelClass="strong-reasoning")
                    else:
                        policy["defaultAutoAction"] = "continue-same-route"
                    _set_task_model_route(state, route)
                    start_task(state, task_id="WS-01", operation_id="start-op", expected_revision=1,
                               source_revision="source", reason="launch")
                    receipt = _model_usage_receipt(route)
                    receipt["usage"]["billableTokens"] = route["maxBillableTokens"] + 1
                    usage = "work/WS-01/attempt-1/model-usage-receipt.json"
                    write_json_create(root / usage, receipt)
                    write_json_create(root / "policy.json", policy)
                    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
                    with self.assertRaises(LifecycleError) as caught:
                        pause_for_budget_decision(
                            state, task_id="WS-01", operation_id="pause", expected_revision=2,
                            source_revision="source", reason="overrun", usage_receipt_path=usage,
                            budget_policy_path="policy.json",
                            decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
                        )
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*") if p.is_file()})

    def test_available_auto_action_still_records_a_pending_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = _write_state(root, phase="RUNNING")
            policy = _budget_policy(mode="auto")
            policy["allowedActions"].append("continue-same-route")
            _pause_budget_overrun(root, state, policy=policy)
            paused = json.loads(state.read_bytes())
            self.assertEqual(paused["phase"], "WAITING_FOR_BUDGET_DECISION")
            self.assertEqual(paused["tasks"][0]["budgetDecision"]["selectedAction"], "reroute-cheaper")
            self.assertEqual(paused["tasks"][0]["budgetAutoReroutes"], 1)

    def test_budget_decision_stays_pending_without_effective_cap_enforcement(self) -> None:
        max_integer = 2**63 - 1

        def apply_case(schema_version, deltas, expected_code, *, include_path=True) -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", schema_version=schema_version)
                policy = _budget_policy(mode="manual")
                policy["allowedActions"].insert(0, "continue-same-route")
                _pause_budget_overrun(root, state_path, policy=policy)
                pending = "work/WS-01/attempt-1/budget-decision.json"
                applied = "work/WS-01/attempt-1/budget-decision-applied.json"
                cap_deltas_path = "work/WS-01/attempt-1/cap-deltas.json"
                inputs = [state_path, root / "events.jsonl", root / pending]
                if include_path:
                    write_json_create(root / cap_deltas_path, deltas)
                    inputs.append(root / cap_deltas_path)
                before = [path.read_bytes() for path in inputs]

                with self.assertRaises(LifecycleError) as raised:
                    apply_budget_decision(
                        state_path,
                        task_id="WS-01",
                        operation_id="budget-apply-op",
                        expected_revision=3,
                        source_revision="source",
                        decision_receipt_path=pending,
                        action="continue-same-route",
                        applied_receipt_path=applied,
                        cap_deltas_path=cap_deltas_path if include_path else None,
                        operator_identity_hash="operator-hash",
                        reason="operator requested continuation",
                    )

                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual([path.read_bytes() for path in inputs], before)
                self.assertFalse((root / applied).exists())

        for schema_version in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            with self.subTest(schema_version=schema_version):
                apply_case(schema_version, {"maxBillableTokens": 240000}, "budget-cap-enforcement-unavailable")

        valid_deltas = (
            {"maxBillableTokens": 1},
            {"maxInvocations": 1},
            {"maxWallSeconds": 1},
            {"maxReworkRounds": 1},
            {"maxReworkRounds": 0},
            {
                "maxBillableTokens": max_integer,
                "maxInvocations": max_integer,
                "maxWallSeconds": max_integer,
                "maxReworkRounds": max_integer,
            },
        )
        invalid_deltas = (
            {},
            {"unknown": 1},
            {"maxBillableTokens": True},
            {"maxBillableTokens": 1.0},
            {"maxBillableTokens": "1"},
            {"maxBillableTokens": None},
            {"maxBillableTokens": [1]},
            {"maxBillableTokens": {"cap": 1}},
            {"maxBillableTokens": 0},
            {"maxInvocations": 0},
            {"maxWallSeconds": 0},
            {"maxReworkRounds": -1},
            {"maxBillableTokens": max_integer + 1},
            {"maxReworkRounds": max_integer + 1},
            {"maxBillableTokens": 1, "unknown": 1},
            {"maxBillableTokens": 1, "maxInvocations": 0},
        )
        for deltas in valid_deltas:
            with self.subTest(deltas=deltas):
                apply_case(WORKFLOW_STATE_V7, deltas, "budget-cap-enforcement-unavailable")
        for deltas in invalid_deltas:
            with self.subTest(deltas=deltas):
                apply_case(WORKFLOW_STATE_V7, deltas, "invalid-cap-deltas")
        with self.subTest(deltas="missing"):
            apply_case(WORKFLOW_STATE_V7, None, "cap-deltas-required", include_path=False)

    def test_budget_split_is_task_blocked_and_generic_resolve_is_rejected(self) -> None:
        for schema_version in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            with self.subTest(schema_version=schema_version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=schema_version)
                _pause_budget_overrun(root, state_path)
                write_json_create(root / "work/WS-01/attempt-1/split-packet.json", {"taskIds": ["WS-01"]})

                payload = apply_budget_decision(
                    state_path,
                    task_id="WS-01",
                    operation_id="budget-split-op",
                    expected_revision=3,
                    source_revision="source",
                    decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
                    action="split-task",
                    applied_receipt_path="work/WS-01/attempt-1/budget-decision-applied.json",
                    split_packet_path="work/WS-01/attempt-1/split-packet.json",
                    operator_identity_hash="operator-hash",
                    reason="replan the oversized task",
                )

                self.assertEqual(payload["phase"], "BLOCKED")
                self.assertEqual(payload["nextAction"]["type"], "adopt-plan")
                self.assertEqual(payload["tasks"][0]["status"], "BLOCKED")
                self.assertEqual(payload["blocker"]["recoveryRoute"], "replan-task")
                with self.assertRaises(LifecycleError) as raised:
                    resolve_blocker(
                        state_path,
                        operation_id="wrong-generic-resolve",
                        expected_revision=4,
                        reason="must not restore blocked task",
                    )
                self.assertEqual(raised.exception.code, "typed-blocker-route-required")

    def test_budget_abort_cancels_run_instead_of_resuming_blocked_task(self) -> None:
        for schema_version in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            with self.subTest(schema_version=schema_version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", schema_version=schema_version)
                _pause_budget_overrun(root, state_path)

                payload = apply_budget_decision(
                    state_path,
                    task_id="WS-01",
                    operation_id="budget-abort-op",
                    expected_revision=3,
                    source_revision="source",
                    decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
                    action="abort",
                    applied_receipt_path="work/WS-01/attempt-1/budget-decision-applied.json",
                    operator_identity_hash="operator-hash",
                    reason="cancel after budget exhaustion",
                )

                self.assertEqual(payload["phase"], "CANCELLED")
                self.assertEqual(payload["tasks"][0]["status"], "BLOCKED")
                self.assertEqual(payload["blocker"]["recoveryRoute"], "cancel-run")

    def test_missing_reroute_refuses_before_mutating_task(self) -> None:
        for action in ("reroute-cheaper", "reroute-stronger"):
            with self.subTest(action=action):
                state = {"phase": "WAITING_FOR_BUDGET_DECISION"}
                task = {"status": "RUNNING"}
                with self.assertRaises(LifecycleError) as raised:
                    _apply_action(
                        state,
                        task,
                        action=action,
                        next_route=None,
                        split_identity=None,
                        applied_identity={},
                        pending_identity={},
                        reason="operator selected reroute",
                    )

                self.assertEqual(raised.exception.code, "route-decision-required")
                self.assertIn("--route-decision", raised.exception.details["nextAction"])
                self.assertEqual(state, {"phase": "WAITING_FOR_BUDGET_DECISION"})
                self.assertEqual(task, {"status": "RUNNING"})

    def test_budget_decision_apply_reroute_stronger_sets_task_ready(self) -> None:
        for schema_version in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            with self.subTest(schema_version=schema_version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=schema_version)
                _pause_budget_overrun(root, state_path)
                next_route = _model_route()
                next_route["operationId"] = "route-WS-01-reroute"
                next_route["modelClass"] = "strong-reasoning"
                next_route["decisionDigest"] = "8" * 64
                route_path = "routes/WS-01-reroute.json"
                write_json_create(root / route_path, next_route)

                payload = apply_budget_decision(
                    state_path,
                    task_id="WS-01",
                    operation_id="budget-reroute-op",
                    expected_revision=3,
                    source_revision="source",
                    decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
                    action="reroute-stronger",
                    applied_receipt_path="work/WS-01/attempt-1/budget-decision-applied.json",
                    route_decision_path=route_path,
                    operator_identity_hash="operator-hash",
                    reason="operator selected stronger route",
                )

                self.assertEqual(payload["phase"], "RUNNING")
                task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
                self.assertEqual(task["status"], "READY")
                stored = json.loads(state_path.read_text(encoding="utf-8"))
                stored_task = next(item for item in stored["tasks"] if item["id"] == "WS-01")
                self.assertEqual(stored_task["modelRoute"]["modelClass"], "strong-reasoning")
                self.assertNotIn("attemptModelRoute", stored_task)
                applied = json.loads((root / "work/WS-01/attempt-1/budget-decision-applied.json").read_text(encoding="utf-8"))
                self.assertEqual(applied["nextRouteDecisionDigest"], "8" * 64)
                self.assertEqual(applied["nextRouteDecision"]["path"], route_path)

    def test_budget_decision_apply_rejects_critical_review_cheaper_downgrade(self) -> None:
        # NEG-R04-03 Critical Downgrade Auto
        for schema_version in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            with self.subTest(schema_version=schema_version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=schema_version)
                route = _model_route()
                route["criticalReview"] = True
                route["modelClass"] = "strong-reasoning"
                _pause_budget_overrun(root, state_path, route=route)
                cheaper = _model_route()
                cheaper["operationId"] = "route-WS-01-cheaper"
                cheaper["modelClass"] = "budget"
                cheaper["decisionDigest"] = "9" * 64
                route_path = "routes/WS-01-cheaper.json"
                write_json_create(root / route_path, cheaper)

                with self.assertRaises(LifecycleError) as raised:
                    apply_budget_decision(
                        state_path,
                        task_id="WS-01",
                        operation_id="budget-cheaper-op",
                        expected_revision=3,
                        source_revision="source",
                        decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
                        action="reroute-cheaper",
                        applied_receipt_path="work/WS-01/attempt-1/budget-decision-applied.json",
                        route_decision_path=route_path,
                        operator_identity_hash="operator-hash",
                        reason="unsafe downgrade",
                    )

                self.assertEqual(raised.exception.code, "budget-critical-downgrade")

    def test_budget_policy_validates_metered_subscription_and_local_caps(self) -> None:
        policy = _budget_policy(mode="manual")
        result = validate_budget_exceeded_policy(policy)
        self.assertEqual(result["status"], "PASS")

    def test_metered_budget_policy_accepts_advisory_threshold_below_hard_cap(self) -> None:
        policy = _budget_policy(mode="manual")
        policy["budgetModes"]["metered"]["meteredAskThreshold"] = 3.0

        result = validate_budget_exceeded_policy(policy)

        metered = next(item for item in result["checks"] if item["id"] == "metered-usd-cap")
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(metered["advisoryThresholdEnabled"])
        self.assertTrue(metered["advisoryOnly"])

    def test_metered_advisory_threshold_does_not_apply_to_local_or_subscription_modes(self) -> None:
        policy = _budget_policy(mode="manual")
        policy["budgetModes"]["local"]["meteredAskThreshold"] = 3.0
        with self.assertRaises(LifecycleError) as raised:
            validate_budget_exceeded_policy(policy)
        self.assertEqual(raised.exception.code, "invalid-budget-policy")

        policy = _budget_policy(mode="manual")
        policy["budgetModes"]["subscription"]["meteredAskThreshold"] = 3.0
        with self.assertRaises(LifecycleError) as raised:
            validate_budget_exceeded_policy(policy)
        self.assertEqual(raised.exception.code, "invalid-budget-policy")

    def test_metered_advisory_threshold_must_stay_below_hard_cap(self) -> None:
        policy = _budget_policy(mode="manual")
        policy["budgetModes"]["metered"]["meteredAskThreshold"] = policy["budgetModes"]["metered"]["budgetCapUsd"]
        with self.assertRaises(LifecycleError) as raised:
            validate_budget_exceeded_policy(policy)
        self.assertEqual(raised.exception.code, "invalid-budget-policy")

    def test_subscription_budget_policy_requires_max_invocations(self) -> None:
        # NEG-R04-07 Subscription Missing Max Invocations
        policy = _budget_policy(mode="manual")
        del policy["budgetModes"]["subscription"]["maxInvocations"]
        with self.assertRaises(LifecycleError) as raised:
            validate_budget_exceeded_policy(policy)
        self.assertEqual(raised.exception.code, "invalid-budget-policy")

    def test_subscription_and_local_budget_policy_require_token_or_wall_cap(self) -> None:
        # NEG-R04-08 Subscription Local Missing Resource Cap
        policy = _budget_policy(mode="manual")
        policy["budgetModes"]["subscription"].pop("maxBillableTokens")
        policy["budgetModes"]["subscription"].pop("maxWallSeconds")
        with self.assertRaises(LifecycleError) as raised:
            validate_budget_exceeded_policy(policy)
        self.assertEqual(raised.exception.code, "invalid-budget-policy")

    def test_metered_budget_policy_requires_usd_cap(self) -> None:
        # NEG-R04-09 Metered Missing USD Cap
        policy = _budget_policy(mode="manual")
        del policy["budgetModes"]["metered"]["budgetCapUsd"]
        with self.assertRaises(LifecycleError) as raised:
            validate_budget_exceeded_policy(policy)
        self.assertEqual(raised.exception.code, "invalid-budget-policy")

    def test_auto_budget_policy_respects_max_reroutes(self) -> None:
        # NEG-R04-06 Auto Policy Exceeds Max Reroutes
        policy = _budget_policy(mode="auto")
        task = {"budgetAutoReroutes": 1}
        with self.assertRaises(LifecycleError) as raised:
            select_auto_budget_action(policy, task=task, route_decision=_model_route())
        self.assertEqual(raised.exception.code, "budget-auto-reroute-limit")

    def test_auto_budget_policy_rejects_critical_review_cheaper_downgrade(self) -> None:
        policy = _budget_policy(mode="auto")
        route = _model_route()
        route["criticalReview"] = True
        route["modelClass"] = "strong-reasoning"
        action = select_auto_budget_action(policy, task={}, route_decision=route)
        self.assertEqual(action, "reroute-stronger")


if __name__ == "__main__":
    unittest.main()
