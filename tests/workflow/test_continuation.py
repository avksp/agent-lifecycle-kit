from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.audit import build_implementation_audit_report
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, write_json_create
from agent_lifecycle.contracts.schemas import get_schema
from agent_lifecycle.freeze import build_plan_lock_v2
from agent_lifecycle.policy.execution_strategy import resolve_execution_strategy
from agent_lifecycle.workflow import (
    block_run,
    commit_task_result,
    continue_workflow,
    migrate_workflow_state,
    next_action,
    pause_for_external_action,
    resolve_blocker,
    run_workflow_step,
    start_execution,
    start_task,
)
from agent_lifecycle.workflow.state import load_state, write_state_replace
from tests.planning.test_plan_completeness import _manifest as _complete_manifest

from .helpers import _write_canonical_fixture
from .test_final_audit_outcomes import _write_v4_state
from .test_task_acceptance_audit_gate import (
    _write_bundle as _write_audit_bundle,
)
from .test_task_acceptance_audit_gate import (
    _write_result_review,
)
from .test_task_transitions import _strategy_start_inputs
from .test_task_transitions import (
    _write_strategy_start_bundle as _write_direct_strategy_start_bundle,
)
from .test_workflow_run import _write_bundle


def _write_strategy_start_bundle(root: Path, *, project_profile=None):
    # Continuation verifies the complete S2 plan before projecting task start.
    state_path, strategy_path, _ = _write_direct_strategy_start_bundle(
        root,
        project_profile=project_profile,
    )
    manifest_path = root / "tasks/strategy/plan.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    complete = _complete_manifest("S2")
    for key in ("validation", "budgets", "contextLimits", "forbiddenWrites", "finalAuditGates", "packageIntegrity"):
        manifest[key] = complete[key]
    manifest["planFiles"] = ["tasks/strategy/plan.manifest.json"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    lock = build_plan_lock_v2(manifest, repository_root=root)
    manifest_path.with_name("plan.lock.json").write_text(
        json.dumps(lock),
        encoding="utf-8",
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["planDigest"] = canonical_digest(manifest)
    _write_canonical_fixture(state_path, state)

    def load(path):
        return json.loads((root / path).read_text(encoding="utf-8"))

    strategy = resolve_execution_strategy(
        manifest=manifest,
        lock=lock,
        state=state,
        task_id="WS-01",
        adapter_id="codex",
        adapter_host="codex",
        operation_id="start-strategy",
        expected_revision=1,
        source_revision="source",
        requested_risk="auto",
        risk_policy=load("profiles/risk-execution-policy.v1.json"),
        routing_profile=load("profiles/model-routing-profile.v1.json"),
        baseline_profile=load("profiles/lifecycle-baselines.v1.json"),
        host_profile=load("profiles/hosts/codex-live-profile.v1.json"),
        project_profile_digest=(canonical_digest(project_profile) if project_profile is not None else None),
        descriptor=load("adapters/codex/adapter.descriptor.json"),
        capability_manifest=load("adapters/codex/capabilities.manifest.json"),
        target_attempt=1,
        descriptor_path="adapters/codex/adapter.descriptor.json",
        capability_manifest_path="adapters/codex/capabilities.manifest.json",
        project_profile_path=".alk/project-profile.json",
    )
    (root / strategy_path).write_bytes(canonical_bytes(strategy) + b"\n")
    return state_path, strategy_path, strategy


class WorkflowContinuationTests(unittest.TestCase):
    def test_implicitly_unique_task_argv_keeps_the_original_projection_digest(self) -> None:
        import contextlib
        import io

        from agent_lifecycle.cli.main import main

        with tempfile.TemporaryDirectory() as tmp:
            manifest, state = _write_bundle(Path(tmp), phase="RUNNING", task_status="READY")
            projected = _continue(manifest, state, operation_id="implicit-task")
            self.assertEqual(projected["status"], "READY")
            argv = projected["nextAction"]["argv"]
            self.assertNotIn("--task", argv)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(argv[1:])
            self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(json.loads(output.getvalue())["status"], "APPLIED")
            self.assertEqual(json.loads(state.read_bytes())["tasks"][0]["status"], "RUNNING")

    def test_local_next_action_argv_executes_existing_guarded_cli_route(self) -> None:
        import contextlib
        import io

        from agent_lifecycle.cli.main import main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="READY", task_status="READY")
            receipt = _continue(manifest_path, state_path, operation_id="typed-local-start")
            command = receipt["nextAction"]
            self.assertFalse(command["shell"])
            self.assertEqual(command["argv"][:3], ["agent-lifecycle", "workflow", "continue"])
            self.assertEqual(command["continuationActionDigest"], receipt["action"]["actionDigest"])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(command["argv"][1:])
            self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(json.loads(output.getvalue())["status"], "APPLIED")
            self.assertEqual(json.loads(state_path.read_bytes())["stateRevision"], 2)

    def test_local_next_action_does_not_fill_missing_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest, state = _write_bundle(Path(tmp), phase="AWAITING_AUTHORIZATION", task_status="READY")
            before = state.read_bytes()
            receipt = _continue(manifest, state, operation_id="do-not-invent-authorization")
            self.assertEqual(receipt["status"], "INPUT_REQUIRED")
            self.assertIsNone(receipt["nextAction"]["argv"])
            self.assertEqual(state.read_bytes(), before)

    def test_projection_is_read_only_and_ready_for_single_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="READY", task_status="READY")
            before = state_path.read_bytes()
            event_path = root / "events.jsonl"

            receipt = _continue(manifest_path, state_path, operation_id="project-start")

            self.assertEqual(receipt["status"], "READY")
            self.assertEqual(receipt["action"]["route"], "run-start")
            self.assertEqual(receipt["action"]["stateRevision"], 1)
            self.assertFalse(receipt["stateWritten"])
            self.assertFalse(receipt["modelCallsStarted"])
            self.assertEqual(state_path.read_bytes(), before)
            self.assertFalse(event_path.exists())
            self.assertTrue(set(get_schema(receipt["schemaVersion"])["required"]).issubset(receipt))
            self.assertTrue(set(get_schema(receipt["action"]["schemaVersion"])["required"]).issubset(receipt["action"]))
            receipt_body = {key: value for key, value in receipt.items() if key != "receiptDigest"}
            self.assertEqual(receipt["receiptDigest"], canonical_digest(receipt_body))

    def test_apply_commits_exactly_one_existing_transition_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="READY", task_status="READY")
            projection = _continue(manifest_path, state_path, operation_id="apply-start")

            receipt = _continue(
                manifest_path,
                state_path,
                operation_id="apply-start",
                apply=True,
                projected_state_revision=projection["action"]["stateRevision"],
                projected_action_digest=projection["action"]["actionDigest"],
            )

            state = json.loads(state_path.read_text(encoding="utf-8"))
            events = [json.loads(line) for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(receipt["status"], "APPLIED")
            self.assertTrue(receipt["stateWritten"])
            self.assertEqual(receipt["appliedEvent"]["eventType"], "execution-started")
            self.assertEqual(state["phase"], "RUNNING")
            self.assertEqual(state["stateRevision"], 2)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["eventType"], "execution-started")

    def test_apply_rejects_stale_action_digest_without_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="READY", task_status="READY")
            before = state_path.read_bytes()

            receipt = _continue(
                manifest_path,
                state_path,
                operation_id="stale-start",
                apply=True,
                projected_state_revision=1,
                projected_action_digest="f" * 64,
            )

            self.assertEqual(receipt["status"], "BLOCKED")
            self.assertEqual(receipt["blockers"][0]["code"], "continuation-projection-action-mismatch")
            self.assertFalse(receipt["stateWritten"])
            self.assertEqual(state_path.read_bytes(), before)
            self.assertFalse((root / "events.jsonl").exists())

    def test_parallel_ready_tasks_require_explicit_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="RUNNING", task_status="READY")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            second = dict(state["tasks"][0])
            second["id"] = "WS-02"
            state["tasks"].append(second)
            state_path.write_text(json.dumps(state), encoding="utf-8")

            receipt = _continue(manifest_path, state_path, operation_id="ambiguous-task")

            self.assertEqual(receipt["status"], "INPUT_REQUIRED")
            self.assertEqual(receipt["action"]["route"], "task-start")
            self.assertIsNone(receipt["action"]["taskId"])
            self.assertIsNone(receipt["nextAction"]["argv"])
            self.assertEqual(receipt["nextAction"]["status"], "INPUT_REQUIRED")
            self.assertIn("taskId", {item["name"] for item in receipt["requiredInputs"]})

    def test_task_start_projection_and_apply_consume_exact_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, strategy_path, strategy = _write_strategy_start_bundle(root)
            manifest_path = root / "tasks/strategy/plan.manifest.json"
            inputs = _continuation_strategy_inputs(strategy_path)

            projection = _continue(
                manifest_path,
                state_path,
                operation_id="start-strategy",
                inputs=inputs,
            )
            applied = _continue(
                manifest_path,
                state_path,
                operation_id="start-strategy",
                inputs=inputs,
                apply=True,
                projected_state_revision=projection["action"]["stateRevision"],
                projected_action_digest=projection["action"]["actionDigest"],
            )

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(projection["action"]["executionStrategy"]["strategyDigest"], strategy["strategyDigest"])
            self.assertFalse(projection["action"]["executionStrategy"]["modelCallsStarted"])
            self.assertEqual(applied["status"], "APPLIED")
            self.assertEqual(
                state["tasks"][0]["attemptExecutionStrategy"]["strategyDigest"], strategy["strategyDigest"]
            )

    def test_multi_task_wait_does_not_request_an_inapplicable_task_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="RUNNING", task_status="READY")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            second_workstream = dict(manifest["workstreams"][0])
            second_workstream.update({"id": "WS-02", "dependsOn": ["WS-01"], "writes": ["src/second.py"]})
            manifest["workstreams"][0]["dependsOn"] = ["WS-02"]
            manifest["workstreams"].append(second_workstream)
            digest = canonical_digest(manifest)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            (manifest_path.parent / "plan.lock.json").write_text(
                json.dumps({"schemaVersion": "agent-plan-lock.v1", "planRevision": 1, "manifestHash": digest}),
                encoding="utf-8",
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            second_task = dict(state["tasks"][0])
            second_task.update(
                {"id": "WS-02", "status": "PENDING", "dependsOn": ["WS-01"], "writes": ["src/second.py"]}
            )
            state["tasks"][0].update({"status": "PENDING", "dependsOn": ["WS-02"]})
            state["tasks"].append(second_task)
            state["planDigest"] = digest
            state_path.write_text(json.dumps(state), encoding="utf-8")

            receipt = _continue(manifest_path, state_path, operation_id="wait-multiple")

            self.assertEqual(receipt["status"], "WAITING")
            self.assertEqual(receipt["action"]["route"], "wait-for-task-outcome")
            self.assertEqual(receipt["requiredInputs"], [])
            self.assertIsNone(receipt["action"]["taskId"])

    def test_running_task_without_result_is_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="RUNNING", task_status="RUNNING")

            receipt = _continue(manifest_path, state_path, operation_id="wait-result")

            self.assertEqual(receipt["status"], "WAITING")
            self.assertEqual(receipt["action"]["route"], "task-result")
            self.assertIn("result", {item["name"] for item in receipt["requiredInputs"]})
            self.assertFalse(receipt["stateWritten"])

    def test_model_backed_task_result_projects_usage_receipt_requirement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="RUNNING", task_status="RUNNING")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["attemptModelRoute"] = {
                "modelClass": "standard",
                "operationId": "route-op",
                "decisionDigest": "d" * 64,
                "requiresUsageReceipt": True,
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")

            receipt = _continue(manifest_path, state_path, operation_id="model-result")

            required = {item["name"] for item in receipt["requiredInputs"]}
            self.assertEqual(receipt["status"], "WAITING")
            self.assertIn("result", required)
            self.assertIn("modelUsageReceipt", required)

    def test_rework_review_projects_finding_ids_requirement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="RUNNING", task_status="VERIFYING")
            review_path = "work/WS-01/attempt-1/task-review.json"
            write_json_create(root / review_path, {"verdict": "REWORK"})

            receipt = _continue(
                manifest_path,
                state_path,
                operation_id="project-rework",
                inputs={"review": review_path},
            )

            required = {item["name"] for item in receipt["requiredInputs"]}
            self.assertEqual(receipt["status"], "INPUT_REQUIRED")
            self.assertIn("findingIds", required)

    def test_audit_required_task_acceptance_matches_existing_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = _write_audit_bundle(root, phase="RUNNING", task_status="READY", audit_required=True)
            manifest_path = Path(bundle["manifestPath"])
            state_path = Path(bundle["statePath"])
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path, review_path = _write_result_review(root, bundle)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-op",
                expected_revision=2,
                source_revision="source",
                result_path=result_path,
                reason="done",
            )
            missing_audit = _continue(
                manifest_path,
                state_path,
                operation_id="project-missing-audit",
                expected_revision=3,
                inputs={"review": review_path},
            )
            self.assertEqual(missing_audit["status"], "INPUT_REQUIRED")
            self.assertIn("implementationAudit", {item["name"] for item in missing_audit["requiredInputs"]})
            audit = build_implementation_audit_report(
                manifest_path=manifest_path,
                state_path=state_path,
                task_id="WS-01",
                result_path=result_path,
                review_path=review_path,
            )
            self.assertEqual(audit["verdict"], "ACCEPTED")
            audit_path = "work/WS-01/attempt-1/implementation-audit.json"
            write_json_create(root / audit_path, audit)
            inputs = {"review": review_path, "implementationAudit": audit_path}

            projection = _continue(
                manifest_path,
                state_path,
                operation_id="accept-op",
                expected_revision=3,
                inputs=inputs,
            )
            receipt = _continue(
                manifest_path,
                state_path,
                operation_id="accept-op",
                expected_revision=3,
                apply=True,
                projected_state_revision=projection["action"]["stateRevision"],
                projected_action_digest=projection["action"]["actionDigest"],
                inputs=inputs,
            )

            state = json.loads(state_path.read_text(encoding="utf-8"))
            events = [json.loads(line) for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(projection["status"], "READY")
            self.assertEqual(receipt["status"], "APPLIED")
            self.assertEqual(state["tasks"][0]["status"], "ACCEPTED")
            self.assertEqual(state["stateRevision"], 4)
            self.assertEqual(len(events), 3)
            self.assertEqual(events[-1]["eventType"], "task-accepted")

    def test_run_hold_precedes_deferred_audit_without_authorizing_rework(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, state, result, review = _block_pending_review(root, audit_required=True, exhausted=True)
            audit = build_implementation_audit_report(
                manifest_path=manifest,
                state_path=state,
                task_id="WS-01",
                result_path=result,
                review_path=review,
                changed_paths=[],
            )
            self.assertEqual(audit["verdict"], "REWORK")
            path = "work/WS-01/attempt-1/implementation-audit.json"
            write_json_create(root / path, audit)

            def snapshot() -> dict[Path, bytes]:
                return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

            before = snapshot()
            native = next_action(load_state(state))
            for apply in (False, True):
                receipt = _continue(
                    manifest,
                    state,
                    operation_id="inspect",
                    expected_revision=5,
                    apply=apply,
                    inputs={"review": review, "implementationAudit": path},
                )
                self.assertEqual(receipt["status"], "BLOCKED")
                self.assertIsNone(receipt["action"])
                self.assertNotIn("reviewRecoveryEligible", receipt)
                self.assertFalse(any(receipt[k] for k in ("stateWritten", "modelCallsStarted", "hostLaunchStarted")))
                self.assertEqual(snapshot(), before)
                expected = ["implementation-audit-required"]
                if not apply:
                    self.assertEqual(receipt["nextAction"]["projectedAction"], native)
                    expected.insert(0, "REMEDIATION_LIMIT_REACHED")
                self.assertEqual([b["code"] for b in receipt["blockers"]], expected)

    def test_native_review_interruption_projects_recovery_eligibility_before_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path, result_path, review_path = _block_pending_review(root, audit_required=True)
            state = load_state(state_path)
            self.assertEqual(state["tasks"][0]["status"], "VERIFYING")
            native = next_action(state)
            self.assertEqual(native["type"], "request-human-decision")
            run = run_workflow_step(
                state_path=state_path,
                manifest_path=manifest_path,
                operation_id="run",
                expected_revision=5,
                source_revision="source",
            )
            self.assertEqual(run["blockers"], [{"code": "implementation-audit-required", "taskId": "WS-01"}])

            paths = (state_path, root / result_path, root / "events.jsonl")
            before = [path.read_bytes() for path in paths]
            deadline = datetime.fromisoformat(state["tasks"][0]["attemptDeadlineAt"].replace("Z", "+00:00"))
            for expired in (False, True):
                with (
                    self.subTest(expired=expired),
                    patch("agent_lifecycle.workflow.state.datetime", wraps=datetime) as state_clock,
                    patch("agent_lifecycle.workflow.run_transitions.datetime", wraps=datetime) as recovery_clock,
                ):
                    observed = deadline if expired else deadline - timedelta(seconds=1)
                    state_clock.now.return_value = recovery_clock.now.return_value = observed
                    receipt = _continue(manifest_path, state_path, operation_id="recover", expected_revision=5)

                    self.assertEqual(receipt["status"], "BLOCKED")
                    self.assertIs(receipt["reviewRecoveryEligible"], not expired)
                    self.assertIsNone(receipt["action"])
                    self.assertEqual(receipt["requiredInputs"], [])
                    self.assertFalse(receipt["stateWritten"])
                    self.assertFalse(receipt["modelCallsStarted"])
                    self.assertFalse(receipt["hostLaunchStarted"])
                    self.assertEqual(
                        receipt["deadline"],
                        {
                            "effectiveDeadlineAt": deadline.isoformat().replace("+00:00", "Z"),
                            "effectiveDeadlineSource": "attempt",
                            "authorizationRefusalCode": None,
                            "technicalDeadlineExpired": expired,
                        },
                    )
                    action = receipt["nextAction"]
                    self.assertIsNone(action.get("argv"))
                    self.assertEqual(action["blockers"], receipt["blockers"])
                    self.assertEqual(receipt["blockers"][0]["code"], native["blocker"]["code"])
                    for document, digest_field in ((receipt, "receiptDigest"), (action, "actionDigest")):
                        self.assertEqual(
                            document[digest_field],
                            canonical_digest({key: value for key, value in document.items() if key != digest_field}),
                        )
                    if expired:
                        with self.assertRaises(LifecycleError) as refused:
                            resolve_blocker(state_path, operation_id="recover", expected_revision=5, reason="retry")
                        self.assertEqual(refused.exception.code, "review-recovery-deadline-expired")
                        self.assertEqual(receipt["blockers"][1]["code"], refused.exception.code)
                        self.assertIsNone(action["projectedAction"])
                    else:
                        self.assertEqual(action["projectedAction"], native)
                        self.assertEqual(len(receipt["blockers"]), 1)
                    self.assertEqual([path.read_bytes() for path in paths], before)

            stale = _continue(manifest_path, state_path, operation_id="stale", expected_revision=4)
            self.assertIn("state-revision-mismatch", {blocker["code"] for blocker in stale["blockers"]})
            self.assertNotIn("reviewRecoveryEligible", stale)
            self.assertIsNone(stale["nextAction"]["projectedAction"])
            self.assertEqual([path.read_bytes() for path in paths], before)

            refused = _continue(
                manifest_path, state_path, operation_id="wrong-task", expected_revision=5, inputs={"taskId": "WS-99"}
            )
            self.assertFalse(refused["reviewRecoveryEligible"])
            self.assertEqual(refused["blockers"][1]["code"], "continuation-task-ineligible")
            self.assertIsNone(refused["nextAction"]["projectedAction"])
            self.assertEqual([path.read_bytes() for path in paths], before)

            bad_lock = root / "bad.lock.json"
            lock = json.loads(manifest_path.with_name("plan.lock.json").read_bytes())
            write_json_create(bad_lock, {**lock, "manifestHash": "0" * 64})
            refused = _continue(
                manifest_path, state_path, operation_id="bad-lock", expected_revision=5, lock_path=bad_lock
            )
            self.assertEqual(refused["status"], "BLOCKED")
            self.assertNotIn("reviewRecoveryEligible", refused)
            self.assertIsNone(refused["nextAction"]["projectedAction"])
            self.assertEqual([path.read_bytes() for path in paths], before)

            changed_result = before[1] + b"\n"
            paths[1].write_bytes(changed_result)
            refused = _continue(manifest_path, state_path, operation_id="changed-result", expected_revision=5)
            self.assertFalse(refused["reviewRecoveryEligible"])
            self.assertEqual(refused["blockers"][1]["code"], "archived-artifact-changed")
            self.assertIsNone(refused["nextAction"]["projectedAction"])
            self.assertEqual([path.read_bytes() for path in paths], [before[0], changed_result, before[2]])
            paths[1].write_bytes(before[1])

            malformed = load_state(state_path)
            malformed["tasks"][0]["usageIterations"] = None
            write_state_replace(state_path, malformed)
            malformed_before = [path.read_bytes() for path in paths]
            refused = _continue(manifest_path, state_path, operation_id="bad-usage", expected_revision=5)
            self.assertFalse(refused["reviewRecoveryEligible"])
            self.assertEqual(refused["blockers"][1]["code"], "review-recovery-subject-invalid")
            self.assertIsNone(refused["nextAction"]["projectedAction"])
            self.assertEqual([path.read_bytes() for path in paths], malformed_before)
            state_path.write_bytes(before[0])

            malformed = load_state(state_path)
            unrepresentable_deadline = "0001-01-01T00:00:00+01:00"
            malformed["tasks"][0]["attemptDeadlineAt"] = unrepresentable_deadline
            malformed["blocker"]["reviewSubject"]["attemptDeadlineAt"] = unrepresentable_deadline
            write_state_replace(state_path, malformed)
            malformed_before = [path.read_bytes() for path in paths]
            refused = _continue(manifest_path, state_path, operation_id="bad-clock", expected_revision=5)
            self.assertFalse(refused["reviewRecoveryEligible"])
            self.assertEqual(refused["blockers"][1]["code"], "review-recovery-deadline-expired")
            self.assertIsNone(refused.get("deadline"))
            self.assertIsNone(refused["nextAction"]["projectedAction"])
            self.assertEqual([path.read_bytes() for path in paths], malformed_before)
            state_path.write_bytes(before[0])

            resolve_blocker(state_path, operation_id="recover", expected_revision=5, reason="open review window")
            acceptance = _continue(
                manifest_path,
                state_path,
                operation_id="accept",
                expected_revision=6,
                inputs={"review": review_path},
            )
            self.assertEqual(acceptance["status"], "INPUT_REQUIRED")
            self.assertIn("implementationAudit", {item["name"] for item in acceptance["requiredInputs"]})

            no_audit_root = root / "no-audit"
            no_audit_root.mkdir()
            manifest_path, state_path, result_path, _ = _block_pending_review(
                no_audit_root, audit_required=False, pause_external=True
            )
            run = run_workflow_step(
                state_path=state_path,
                manifest_path=manifest_path,
                operation_id="run",
                expected_revision=6,
                source_revision="source",
            )
            self.assertEqual(run["status"], "PASS")
            self.assertEqual(run["nextAction"]["type"], "request-human-decision")
            paths = (state_path, no_audit_root / result_path, no_audit_root / "events.jsonl")
            before = [path.read_bytes() for path in paths]
            receipt = _continue(manifest_path, state_path, operation_id="paused-review", expected_revision=6)
            self.assertTrue(receipt["reviewRecoveryEligible"])
            self.assertEqual(
                receipt["nextAction"]["projectedAction"]["blocker"]["resumePhase"], "WAITING_FOR_EXTERNAL_ACTION"
            )
            self.assertEqual([path.read_bytes() for path in paths], before)
            reread = {**load_state(state_path), "stateRevision": 7}
            with patch("agent_lifecycle.workflow.continuation.load_state", return_value=reread):
                raced = _continue(manifest_path, state_path, operation_id="raced", expected_revision=6)
            self.assertEqual(raced["blockers"][0]["code"], "continuation-state-changed")
            self.assertIsNone(raced["nextAction"]["projectedAction"])
            self.assertFalse(raced["nextAction"]["hostActionRequired"])
            self.assertEqual([path.read_bytes() for path in paths], before)

            for reader in ("load_state", "load_for_update"):
                with (
                    self.subTest(reader=reader),
                    patch(f"agent_lifecycle.workflow.continuation.{reader}", side_effect=FileNotFoundError),
                ):
                    missing = _continue(manifest_path, state_path, operation_id="missing", expected_revision=6)
                self.assertEqual(missing["blockers"][0]["code"], "continuation-state-changed")
                self.assertIsNone(missing["nextAction"]["projectedAction"])
                self.assertFalse(missing["nextAction"]["hostActionRequired"])
                self.assertEqual([path.read_bytes() for path in paths], before)

            bad_manifest = LifecycleError("invalid-json", "audit manifest cannot be parsed")
            with patch("agent_lifecycle.workflow.run.implementation_audit_blockers", side_effect=bad_manifest):
                refused = _continue(manifest_path, state_path, operation_id="audit-failure", expected_revision=6)
            self.assertEqual(refused["blockers"][0]["code"], bad_manifest.code)
            self.assertIsNone(refused["nextAction"]["projectedAction"])
            self.assertFalse(refused["nextAction"]["hostActionRequired"])
            self.assertNotIn("reviewRecoveryEligible", refused)
            self.assertEqual([path.read_bytes() for path in paths], before)

    def test_concurrent_state_change_blocks_apply_without_second_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="READY", task_status="READY")
            projection = _continue(manifest_path, state_path, operation_id="project-before-race")
            start_execution(
                state_path,
                operation_id="concurrent-start",
                expected_revision=1,
                source_revision="source",
                reason="concurrent transition",
            )
            before_apply = state_path.read_bytes()

            receipt = _continue(
                manifest_path,
                state_path,
                operation_id="project-before-race",
                expected_revision=1,
                apply=True,
                projected_state_revision=projection["action"]["stateRevision"],
                projected_action_digest=projection["action"]["actionDigest"],
            )

            self.assertEqual(receipt["status"], "BLOCKED")
            self.assertFalse(receipt["stateWritten"])
            self.assertEqual(state_path.read_bytes(), before_apply)

    def test_finalize_projection_lists_required_integrity_and_quorum_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_v4_state(root)
            manifest_path = _bind_manifest(root, state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["finalAuditOutcome"] = {"verdict": "ACCEPTED"}
            state["proofIntegrityRequired"] = True
            state["reviewMesh"] = {"required": True, "phases": ["final-audit"]}
            state_path.write_text(json.dumps(state), encoding="utf-8")

            receipt = _continue(manifest_path, state_path, operation_id="project-final-inputs")

            required = {item["name"] for item in receipt["requiredInputs"]}
            self.assertEqual(receipt["action"]["route"], "finalize")
            self.assertTrue({"finalAudit", "proof", "proofIntegrity", "reviewMeshQuorum"}.issubset(required))

    def test_absolute_artifact_input_fails_before_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="RUNNING", task_status="RUNNING")
            before = state_path.read_bytes()

            receipt = _continue(
                manifest_path,
                state_path,
                operation_id="absolute-result",
                inputs={"result": "/tmp/result.json"},
            )

            self.assertEqual(receipt["status"], "BLOCKED")
            self.assertEqual(receipt["blockers"][0]["code"], "invalid-repo-path")
            self.assertEqual(state_path.read_bytes(), before)

    def test_supported_route_projection_matrix(self) -> None:
        cases = [
            ("AWAITING_AUTHORIZATION", "READY", "authorize"),
            ("READY", "READY", "run-start"),
            ("RUNNING", "READY", "task-start"),
            ("RUNNING", "RUNNING", "task-result"),
            ("RUNNING", "VERIFYING", "task-review-apply"),
        ]
        for phase, task_status, route in cases:
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest_path, state_path = _write_bundle(root, phase=phase, task_status=task_status)
                if phase == "AWAITING_AUTHORIZATION":
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    state["authorization"] = {"required": True, "granted": False}
                    state["startMode"] = "approval-required"
                    state_path.write_text(json.dumps(state), encoding="utf-8")

                receipt = _continue(manifest_path, state_path, operation_id=f"project-{route}")

                self.assertEqual(receipt["action"]["route"], route)
                self.assertFalse(receipt["stateWritten"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_v4_state(root)
            manifest_path = _bind_manifest(root, state_path)
            outcome = _continue(manifest_path, state_path, operation_id="project-final-outcome")
            self.assertEqual(outcome["action"]["route"], "final-audit-outcome")

            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["finalAuditOutcome"] = {"verdict": "ACCEPTED"}
            state_path.write_text(json.dumps(state), encoding="utf-8")
            finalization = _continue(manifest_path, state_path, operation_id="project-finalize")
            self.assertEqual(finalization["action"]["route"], "finalize")

    def test_plan_only_is_explicitly_blocked_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, state_path = _write_bundle(root, phase="PLAN_ONLY", task_status="READY")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["schemaVersion"] = "agent-workflow-state.v4"
            state["startMode"] = "plan-only"
            state["authorization"] = {"required": False, "granted": False}
            state["operationLedger"] = {}
            state["blocker"] = None
            state_path.write_text(json.dumps(state), encoding="utf-8")
            before = state_path.read_bytes()

            receipt = _continue(manifest_path, state_path, operation_id="plan-only")

            self.assertEqual(receipt["status"], "BLOCKED")
            self.assertEqual(receipt["blockers"][0]["code"], "continuation-route-non-mutating")
            self.assertEqual(state_path.read_bytes(), before)


def _block_pending_review(
    root: Path, *, audit_required: bool, pause_external: bool = False, exhausted: bool = False
) -> tuple[Path, Path, str, str]:
    bundle = _write_audit_bundle(root, phase="RUNNING", task_status="READY", audit_required=audit_required)
    state_path = Path(bundle["statePath"])
    manifest_path = Path(bundle["manifestPath"])
    state = load_state(state_path)
    now = datetime.now(UTC)
    state["runDeadlineAt"] = (now + timedelta(minutes=10)).isoformat()
    state["authorization"]["expiresAt"] = (now + timedelta(minutes=15)).isoformat()
    state["budgets"] = {"maxTaskWallSeconds": 300}
    write_state_replace(state_path, state)
    migrate_workflow_state(state_path, operation_id="migrate", expected_revision=1, source_revision="source")
    start_task(
        state_path,
        task_id="WS-01",
        operation_id="start",
        expected_revision=2,
        source_revision="source",
        reason="launch",
    )
    result_path, review_path = _write_result_review(root, bundle)
    commit_task_result(
        state_path,
        task_id="WS-01",
        operation_id="result",
        expected_revision=3,
        source_revision="source",
        result_path=result_path,
        reason="candidate ready",
    )
    revision = 4
    if pause_external:
        pause_for_external_action(
            state_path,
            operation_id="pause",
            expected_revision=revision,
            action_id="operator-input",
            receipt_path="external/receipt.json",
            reason="wait for operator input",
        )
        revision += 1
    block_run(
        state_path,
        operation_id="interrupt",
        expected_revision=revision,
        blocker_code="REMEDIATION_LIMIT_REACHED" if exhausted else "review-response-missing",
        review_task_id=None if exhausted else "WS-01",
        reason="attempt limit reached" if exhausted else "review response missing",
    )
    return manifest_path, state_path, result_path, review_path


def _continue(
    manifest_path: Path,
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int = 1,
    lock_path: Path | None = None,
    apply: bool = False,
    projected_state_revision: int | None = None,
    projected_action_digest: str | None = None,
    inputs: dict[str, object] | None = None,
) -> dict[str, object]:
    return continue_workflow(
        state_path=state_path,
        manifest_path=manifest_path,
        operation_id=operation_id,
        expected_revision=expected_revision,
        source_revision="source",
        reason="test continuation",
        lock_path=lock_path,
        apply=apply,
        projected_state_revision=projected_state_revision,
        projected_action_digest=projected_action_digest,
        inputs=inputs,
    )


def _continuation_strategy_inputs(strategy_path: str) -> dict[str, object]:
    inputs = _strategy_start_inputs()
    return {
        "executionStrategy": strategy_path,
        "strategyRequestedRisk": inputs["requestedRisk"],
        "strategyRiskPolicy": inputs["riskPolicyPath"],
        "strategyRoutingProfile": inputs["routingProfilePath"],
        "strategyBaselineProfile": inputs["baselineProfilePath"],
        "strategyHostProfile": inputs["hostProfilePath"],
        "strategyDescriptor": inputs["descriptorPath"],
        "strategyCapabilityManifest": inputs["capabilityManifestPath"],
        "strategyProjectProfile": inputs["projectProfilePath"],
    }


def _bind_manifest(root: Path, state_path: Path) -> Path:
    manifest = {
        "status": "FROZEN",
        "planRevision": 1,
        "package": {"id": "package", "planArtifactRoot": "plans/package"},
        "specification": {
            "tier": "S1",
            "requirements": [{"id": "REQ-1", "description": "Fixture work"}],
        },
        "validation": {"commands": ["python -m unittest"]},
        "releaseImpact": "Non-release single-owner workflow fixture.",
        "readOnly": [],
        "forbiddenWrites": [],
        "leadOwned": [],
        "workstreams": [
            {
                "id": "WS-01",
                "title": "Task",
                "owner": "worker",
                "reviewer": "reviewer",
                "dependsOn": [],
                "writes": ["src/example.py"],
                "acceptanceIds": ["AC-01"],
                "evidenceIds": ["EV-01"],
            }
        ],
        "acceptance": {"criteria": [{"id": "AC-01", "requirementIds": ["REQ-1"], "evidenceIds": ["EV-01"]}]},
    }
    digest = canonical_digest(manifest)
    manifest_path = root / "plans/package/plan.manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (manifest_path.parent / "plan.lock.json").write_text(
        json.dumps({"schemaVersion": "agent-plan-lock.v1", "planRevision": 1, "manifestHash": digest}),
        encoding="utf-8",
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["planDigest"] = digest
    state_path.write_text(json.dumps(state), encoding="utf-8")
    return manifest_path


if __name__ == "__main__":
    unittest.main()
