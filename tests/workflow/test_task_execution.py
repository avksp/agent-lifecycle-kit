from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
try:
    from .helpers import (
        LifecycleError,
        _fresh_result,
        _gate,
        _initialize_managed_git_state,
        _model_route,
        _model_usage_receipt,
        _result,
        _review,
        _set_task_model_route,
        _write_canonical_fixture,
        _write_gate_receipt,
        _write_state,
        accept_task,
        canonical_digest,
        commit_task_result,
        rework_task,
        start_task,
        write_json_create,
    )
except ImportError:
    from helpers import (
        LifecycleError,
        _fresh_result,
        _gate,
        _initialize_managed_git_state,
        _model_route,
        _model_usage_receipt,
        _result,
        _review,
        _set_task_model_route,
        _write_canonical_fixture,
        _write_gate_receipt,
        _write_state,
        accept_task,
        canonical_digest,
        commit_task_result,
        rework_task,
        start_task,
        write_json_create,
    )

from agent_lifecycle.cli import main  # noqa: E402
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3, WORKFLOW_STATE_V7  # noqa: E402
from agent_lifecycle.contracts.workflow_storage import task_evidence  # noqa: E402
from agent_lifecycle.contracts.workflow_storage_schemas import is_storage_reference  # noqa: E402
from agent_lifecycle.workflow.state import load_state  # noqa: E402


def _prepare_rework_review(
    root: Path,
    *,
    max_attempts: int = 2,
    occupy_first: bool = False,
    schema_version: str = WORKFLOW_STATE_V7,
    reviewer_id: str = "reviewer",
    finding_ids: tuple[str, ...] = ("F-REWORK-1",),
) -> tuple[Path, str]:
    state_path = _write_state(root, phase="RUNNING", max_attempts=max_attempts, schema_version=schema_version)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["budgets"]["remediationMode"] = "ask"
    _write_canonical_fixture(state_path, state)
    if occupy_first:
        occupied = root / "work/WS-01/attempt-1/task-result.json"
        occupied.parent.mkdir(parents=True)
        occupied.write_text("{}", encoding="utf-8")
    start_task(
        state_path,
        task_id="WS-01",
        operation_id="start-prepare",
        expected_revision=1,
        source_revision="source",
        reason="prepare rework",
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    attempt = state["tasks"][0]["attempt"]
    result_path = f"work/WS-01/attempt-{attempt}/task-result.json"
    result = _result(attempt=attempt)
    write_json_create(root / result_path, result)
    commit_task_result(
        state_path,
        task_id="WS-01",
        operation_id="result-prepare",
        expected_revision=2,
        source_revision="source",
        result_path=result_path,
        reason="prepare result",
    )
    review_path = f"work/WS-01/attempt-{attempt}/task-review.json"
    review = _review(attempt=attempt, result_hash=canonical_digest(result))
    review["verdict"] = "REWORK"
    review["reviewer"]["id"] = reviewer_id
    review["findings"] = [
        {"id": finding_id, "severity": "HIGH", "status": "open", "message": "revise implementation"}
        for finding_id in finding_ids
    ]
    write_json_create(root / review_path, review)
    return state_path, review_path


class WorkflowTaskExecutionTests(unittest.TestCase):
    def test_start_task_rejects_non_integer_attempt_budget(self) -> None:
        for schema, code, message in (
            (WORKFLOW_STATE_V3, "task-attempt-budget-invalid", "maxTaskAttempts must be an integer"),
            (WORKFLOW_STATE_V7, "workflow-storage-invalid", "Frozen maxTaskAttempts is invalid"),
        ):
            with self.subTest(schema=schema), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", schema_version=schema)
                state = load_state(state_path)
                state["budgets"]["maxTaskAttempts"] = "2"
                if schema == WORKFLOW_STATE_V7:
                    _write_canonical_fixture(state_path, state)
                else:
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                before = state_path.read_bytes()

                with self.assertRaisesRegex(LifecycleError, message) as raised:
                    start_task(
                        state_path,
                        task_id="WS-01",
                        operation_id="start-invalid-budget",
                        expected_revision=1,
                        source_revision="source",
                        reason="launch",
                    )

                self.assertEqual(raised.exception.code, code)
                self.assertEqual(state_path.read_bytes(), before)
                self.assertEqual(list(root.iterdir()), [state_path])

    def test_start_task_skips_occupied_attempt_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=WORKFLOW_STATE_V7)
            occupied = root / "work/WS-01/attempt-1/task-result.json"
            occupied.parent.mkdir(parents=True)
            occupied.write_text("{}", encoding="utf-8")
            payload = start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["status"], "RUNNING")
            self.assertEqual(task["attempt"], 2)
            stored = load_state(state_path)
            self.assertEqual(stored["schemaVersion"], WORKFLOW_STATE_V7)
            self.assertEqual(stored["tasks"][0]["attempt"], 2)
            self.assertEqual(stored["tasks"][0]["attemptHistoryStart"], 2)
            self.assertEqual(occupied.read_text(encoding="utf-8"), "{}")

    def test_start_task_rejects_preseeded_history_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=WORKFLOW_STATE_V7)
            state = load_state(state_path)
            state["tasks"][0]["attemptHistoryStart"] = 2
            _write_canonical_fixture(state_path, state)
            before = state_path.read_bytes()

            with self.assertRaisesRegex(LifecycleError, "task attempt history start is invalid") as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-preseeded-history",
                    expected_revision=1,
                    source_revision="source",
                    reason="must fail closed",
                )

            self.assertEqual(raised.exception.code, "task-attempt-history-invalid")
            self.assertEqual(state_path.read_bytes(), before)
            self.assertEqual(list(root.iterdir()), [state_path])

    def test_rework_cannot_skip_an_occupied_slot_after_history_begins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, review = _prepare_rework_review(root, max_attempts=4)
            args = dict(task_id="WS-01", source_revision="source", reason="fixture")
            rework_task(
                state,
                operation_id="rework-1",
                expected_revision=3,
                review_path=review,
                finding_ids=["F-REWORK-1"],
                **args,
            )
            occupied = root / "work/WS-01/attempt-2/task-result.json"
            occupied.parent.mkdir(parents=True, exist_ok=True)
            occupied.write_bytes(b"{}")
            journal = root / "events.jsonl"
            before = state.read_bytes(), journal.read_bytes()
            with self.assertRaises(LifecycleError) as raised:
                start_task(state, operation_id="start-gap", expected_revision=4, **args)
            self.assertEqual(raised.exception.code, "task-attempt-output-conflict")
            self.assertEqual(raised.exception.details["attempt"], 2)
            self.assertEqual((state.read_bytes(), journal.read_bytes()), before)
            self.assertEqual(occupied.read_bytes(), b"{}")
            occupied.unlink()
            start_task(state, operation_id="start-recovered", expected_revision=4, **args)
            self.assertEqual(load_state(state)["tasks"][0]["attempt"], 2)

    def test_rework_continues_from_first_current_plan_attempt_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root, max_attempts=3, occupy_first=True)

            rework_task(
                state_path,
                task_id="WS-01",
                operation_id="rework-current-plan-attempt-two",
                expected_revision=3,
                source_revision="source",
                review_path=review_path,
                finding_ids=["F-REWORK-1"],
                reason="rework the first current-plan attempt",
            )
            payload = start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-current-plan-attempt-three",
                expected_revision=4,
                source_revision="source",
                reason="continue current-plan history",
            )

            task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["attempt"], 3)
            stored = json.loads(state_path.read_text(encoding="utf-8"))["tasks"][0]
            self.assertEqual(stored["attemptHistoryStart"], 2)
            self.assertEqual([entry["attempt"] for entry in stored["attemptHistory"]], [2])

    def test_rework_rejects_removed_current_plan_history_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root, max_attempts=3, occupy_first=True)
            rework_task(
                state_path,
                task_id="WS-01",
                operation_id="rework-current-plan-attempt-two",
                expected_revision=3,
                source_revision="source",
                review_path=review_path,
                finding_ids=["F-REWORK-1"],
                reason="prepare marker tamper",
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0].pop("attemptHistoryStart")
            _write_canonical_fixture(state_path, state)

            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-without-history-start",
                    expected_revision=4,
                    source_revision="source",
                    reason="must fail closed",
                )

            self.assertEqual(raised.exception.code, "task-attempt-history-invalid")

    def test_start_task_requires_pre_launch_gate_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            state = load_state(state_path)
            state["tasks"][0]["controllerGates"] = [_gate("G-PRE", ["pre-launch"])]
            _write_canonical_fixture(state_path, state)
            before = state_path.read_bytes()

            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-op",
                    expected_revision=1,
                    source_revision="source",
                    reason="launch",
                )

            self.assertEqual(raised.exception.code, "controller-gate-receipt-missing")
            self.assertEqual(
                raised.exception.details,
                {
                    "gateId": "G-PRE",
                    "phase": "pre-launch",
                    "receiptPath": "gates/G-PRE/WS-01/attempt-1/pre-launch-start-op.json",
                },
            )
            self.assertEqual(state_path.read_bytes(), before)
            self.assertEqual(list(root.iterdir()), [state_path])

    def test_start_task_records_pre_launch_gate_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            gate = _gate("G-PRE", ["pre-launch"])
            state = load_state(state_path)
            state["tasks"][0]["controllerGates"] = [gate]
            _write_canonical_fixture(state_path, state)
            _write_gate_receipt(root, gate, phase="pre-launch", operation_id="start-op", attempt=1)
            payload = start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["status"], "RUNNING")
            stored = load_state(state_path)
            self.assertEqual(stored["schemaVersion"], WORKFLOW_STATE_V7)
            stored_task = next(item for item in stored["tasks"] if item["id"] == "WS-01")
            self.assertEqual(stored_task["attempt"], 1)
            self.assertEqual(stored_task["attemptBaseRevision"], "source")
            receipt_path = "gates/G-PRE/WS-01/attempt-1/pre-launch-start-op.json"
            receipt_bytes = (root / receipt_path).read_bytes()
            self.assertEqual(
                stored_task["controllerGateReceipts"],
                [
                    {
                        "gateId": "G-PRE",
                        "phase": "pre-launch",
                        "operationId": "start-op",
                        "attempt": 1,
                        "path": receipt_path,
                        "sha256": canonical_digest(json.loads(receipt_bytes)),
                        "bytes": len(receipt_bytes),
                    }
                ],
            )

    def test_start_task_accepts_state_level_gate_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            gate = _gate("G-PRE", ["pre-launch"])
            gate["dependsOnGateIds"] = ["G-AUTH"]
            state = load_state(state_path)
            state["tasks"][0]["controllerGates"] = [gate]
            _write_canonical_fixture(state_path, state)
            _write_gate_receipt(root, gate, phase="pre-launch", operation_id="start-op", attempt=1)

            before = state_path.read_bytes()
            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-op",
                    expected_revision=1,
                    source_revision="source",
                    reason="launch",
                )
            self.assertEqual(raised.exception.code, "controller-gate-dependency-missing")
            self.assertEqual(raised.exception.details, {"missing": ["G-AUTH"]})
            self.assertEqual(state_path.read_bytes(), before)
            self.assertFalse((root / "events.jsonl").exists())

            dependency = {"gateId": "G-AUTH", "path": "gates/auth.json"}
            state["controllerGateReceipts"] = [dependency]
            _write_canonical_fixture(state_path, state)
            payload = start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )

            task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["status"], "RUNNING")
            stored = load_state(state_path)
            self.assertEqual(stored["schemaVersion"], WORKFLOW_STATE_V7)
            self.assertEqual(stored["controllerGateReceipts"], [dependency])
            self.assertEqual(stored["tasks"][0]["attempt"], 1)
            self.assertEqual([receipt["gateId"] for receipt in stored["tasks"][0]["controllerGateReceipts"]], ["G-PRE"])

    def test_commit_result_requires_post_attempt_gate_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["controllerGateReceipts"] = []
            state["tasks"][0]["controllerGates"] = [_gate("G-POST", ["post-attempt"])]
            _write_canonical_fixture(state_path, state)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / result_path, _result(attempt=1))
            with self.assertRaises(LifecycleError):
                commit_task_result(
                    state_path,
                    task_id="WS-01",
                    operation_id="result-op",
                    expected_revision=2,
                    source_revision="source",
                    result_path=result_path,
                    reason="done",
                )

    def test_commit_result_requires_complete_worker_identity_before_state_change(self) -> None:
        mutations = (
            ("actor", None),
            ("actor", ""),
            ("actorRunId", None),
            ("actorRunId", ""),
        )
        for field, value in mutations:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-op",
                    expected_revision=1,
                    source_revision="source",
                    reason="launch",
                )
                result = _result(attempt=1)
                if value is None:
                    result.pop(field)
                else:
                    result[field] = value
                result_path = "work/WS-01/attempt-1/task-result.json"
                write_json_create(root / result_path, result)
                before_state = state_path.read_bytes()
                before_events = (root / "events.jsonl").read_bytes()

                with self.assertRaises(LifecycleError) as raised:
                    commit_task_result(
                        state_path,
                        task_id="WS-01",
                        operation_id=f"result-{field}-{value!r}",
                        expected_revision=2,
                        source_revision="source",
                        result_path=result_path,
                        reason="done",
                    )

                self.assertEqual(raised.exception.code, "task-result-invalid")
                self.assertEqual(state_path.read_bytes(), before_state)
                self.assertEqual((root / "events.jsonl").read_bytes(), before_events)

    def test_task_accept_cli_rejects_missing_review_id_without_traceback_or_state_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-cli-review-id",
                expected_revision=1,
                source_revision="source",
                reason="prepare CLI review",
            )
            result = _result(attempt=1)
            result_path = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / result_path, result)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-cli-review-id",
                expected_revision=2,
                source_revision="source",
                result_path=result_path,
                reason="prepare CLI review",
            )
            review = _review(attempt=1, result_hash=canonical_digest(result))
            review.pop("reviewId")
            review_path = "work/WS-01/attempt-1/task-review.json"
            write_json_create(root / review_path, review)
            before_state = state_path.read_bytes()
            before_events = (root / "events.jsonl").read_bytes()
            stdout = StringIO()

            with redirect_stdout(stdout):
                code = main(
                    [
                        "workflow",
                        "task-accept",
                        "--state",
                        str(state_path),
                        "--task",
                        "WS-01",
                        "--operation-id",
                        "accept-cli-review-id",
                        "--expected-revision",
                        "3",
                        "--review",
                        review_path,
                        "--reason",
                        "reject incomplete review identity",
                    ]
                )

            payload = json.loads(stdout.getvalue())
            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "task-review-invalid")
            self.assertNotIn("traceback", stdout.getvalue().lower())
            self.assertNotEqual(payload["code"], "cli-unexpected-error")
            self.assertEqual(state_path.read_bytes(), before_state)
            self.assertEqual((root / "events.jsonl").read_bytes(), before_events)

    def test_commit_result_and_accept_review_unlocks_next_phase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _result(attempt=1)
            write_json_create(root / result_path, result)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-op",
                expected_revision=2,
                source_revision="source",
                result_path=result_path,
                reason="done",
            )
            review_path = "work/WS-01/attempt-1/task-review.json"
            review = _review(attempt=1, result_hash=canonical_digest(result))
            write_json_create(root / review_path, review)
            payload = accept_task(
                state_path,
                task_id="WS-01",
                operation_id="accept-op",
                expected_revision=3,
                review_path=review_path,
                reason="accepted",
            )
            task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["status"], "ACCEPTED")
            self.assertEqual(payload["phase"], "FINAL_AUDIT")
            stored = load_state(state_path)
            stored_task = next(item for item in stored["tasks"] if item["id"] == "WS-01")
            self.assertEqual(stored["schemaVersion"], WORKFLOW_STATE_V7)
            self.assertTrue(is_storage_reference(stored_task["ownershipReceipt"]))
            receipt = task_evidence(root, stored, stored_task, "ownershipReceipt")
            self.assertEqual(receipt["status"], "PASS")

    def test_commit_result_requires_model_usage_receipt_for_model_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            _set_task_model_route(state_path, _model_route())
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / result_path, _result(attempt=1))

            with self.assertRaises(LifecycleError) as raised:
                commit_task_result(
                    state_path,
                    task_id="WS-01",
                    operation_id="result-op",
                    expected_revision=2,
                    source_revision="source",
                    result_path=result_path,
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "model-usage-receipt-required")

    def test_commit_result_records_valid_model_usage_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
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
            result_path = "work/WS-01/attempt-1/task-result.json"
            usage_path = "work/WS-01/attempt-1/model-usage-receipt.json"
            result = _result(attempt=1)
            write_json_create(root / result_path, result)
            write_json_create(root / usage_path, _model_usage_receipt(route))

            payload = commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-op",
                expected_revision=2,
                source_revision="source",
                result_path=result_path,
                model_usage_receipt_path=usage_path,
                reason="done",
            )

            task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["status"], "VERIFYING")
            stored = json.loads(state_path.read_text(encoding="utf-8"))
            stored_task = next(item for item in stored["tasks"] if item["id"] == "WS-01")
            self.assertEqual(stored_task["modelUsageReceipt"]["modelClass"], "standard-code")
            self.assertEqual(stored_task["modelUsageReceipt"]["validation"]["status"], "PASS")

    def _usage_attempt(self, root, tokens, *, ceiling=None, extra=None, binding=None, version=WORKFLOW_STATE_V7):
        state = _write_state(root, phase="RUNNING", schema_version=version)
        route = _model_route()
        _set_task_model_route(state, route)
        start_task(state, task_id="WS-01", operation_id="start-op", expected_revision=1,
                   source_revision="source", reason="launch")
        if binding:
            data = json.loads(state.read_bytes())
            caps = {"maxBillableTokens": 100, "maxInvocations": 2, "maxWallSeconds": 120}
            data["tasks"][0][binding] = {"resourceCaps": caps}
            _write_canonical_fixture(state, data)
        base = "work/WS-01/attempt-1/"
        result = _result(attempt=1)
        receipt = _model_usage_receipt(route)
        receipt["usage"] = {"billableTokens": tokens}
        receipt.update(extra or {})
        write_json_create(root / base / "task-result.json", result)
        write_json_create(root / base / "model-usage-receipt.json", receipt)
        if ceiling is not None:
            limits = {"billableTokens": ceiling, "toolCalls": 1}
            write_json_create(root / "limits.json", {"hardCeilings": {"S1": limits, "S2": limits}})
        args = dict(task_id="WS-01", operation_id="result-op", expected_revision=2, source_revision="source",
                    result_path=base + "task-result.json", model_usage_receipt_path=base + "model-usage-receipt.json",
                    budget_targets_path="limits.json" if ceiling is not None else None, reason="done")
        return state, args, receipt, result

    def test_token_comparisons_survive_review_and_acceptance(self) -> None:
        route = {"id": "route-max-billable-tokens", "limit": 120000}
        hard = {"id": "hard-ceiling-billableTokens", "limit": 100, "tier": "S1"}
        for tokens, ceiling, failures in (
            (120000, 120000, []), (120001, None, [route]), (101, 100, [hard]), (120001, 100, [route, hard]),
        ):
            with self.subTest(tokens=tokens, ceiling=ceiling), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state, args, receipt, result = self._usage_attempt(root, tokens, ceiling=ceiling)
                reply = commit_task_result(state, **args)
                codes = ["model-usage-token-overrun"] if failures else []
                codes.append("model-usage-unavailable")
                self.assertEqual(reply["tasks"][0]["usageWarningCodes"], codes)
                task = json.loads(state.read_bytes())["tasks"][0]
                self.assertEqual(task["status"], "VERIFYING")
                recorded = task["modelUsageReceipt"]
                self.assertEqual(recorded["usage"], receipt["usage"])
                validation = recorded["validation"]
                self.assertEqual(validation["status"], "FAIL" if failures else "PASS")
                self.assertEqual(validation["warnings"][0]["code"], "model-usage-unavailable")
                expected = [dict(item, status="FAIL", value=tokens) for item in failures]
                self.assertEqual([c for c in validation.get("checks", []) if c["status"] == "FAIL"], expected)
                warnings = [{"code": "model-usage-token-overrun", "checks": expected}] if failures else []
                self.assertEqual(validation["warnings"][1:], warnings)
                review_path = "work/WS-01/attempt-1/task-review.json"
                write_json_create(root / review_path, _review(attempt=1, result_hash=canonical_digest(result)))
                reply = accept_task(state, task_id="WS-01", operation_id="accept-op", expected_revision=3,
                            review_path=review_path, reason="accepted")
                self.assertEqual(reply["tasks"][0]["usageWarningCodes"], codes)
                accepted = json.loads(state.read_bytes())["tasks"][0]
                self.assertEqual(accepted["status"], "ACCEPTED")
                self.assertNotIn("usageWarningCodes", accepted)
                self.assertEqual(accepted["modelUsageReceipt"], recorded)
                self.assertEqual(accepted["modelRoute"], _model_route())

    def test_compact_usage_warnings_only_show_known_current_codes(self) -> None:
        from agent_lifecycle.workflow.state import summarize_state

        with tempfile.TemporaryDirectory() as tmp:
            path = _write_state(Path(tmp), phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            state = load_state(path)
            task = state["tasks"][0]
            warning = {"code": "model-usage-unavailable", "details": "private"}
            valid = {"warnings": [warning, warning]}
            task["attemptHistory"] = [{"modelUsageReceipt": {"validation": valid}}]
            for receipt in (None, [], {"validation": False}, {"riskValidation": {"warnings": "bad"}}):
                task["modelUsageReceipt"] = receipt
                self.assertNotIn("usageWarningCodes", summarize_state(path, state)["tasks"][0])
            task["modelUsageReceipt"] = {
                "validation": {"warnings": [None, {"code": []}, {"code": "private"}, warning]},
                "riskValidation": valid,
            }
            before = canonical_digest(state)
            summary = summarize_state(path, state)
            self.assertEqual(summary["tasks"][0]["usageWarningCodes"], ["model-usage-unavailable"])
            self.assertEqual(canonical_digest(state), before)

    def test_absent_null_and_zero_tokens_remain_distinct_at_commit(self) -> None:
        missing = ["cumulativeContextBytes", "inputTokens", "outputTokens", "toolCalls", "wallSeconds"]
        for usage in ({}, {"billableTokens": None}, {"billableTokens": 0}):
            with self.subTest(usage=usage), tempfile.TemporaryDirectory() as tmp:
                state, args, _, _ = self._usage_attempt(Path(tmp), None, extra={"usage": usage})
                commit_task_result(state, **args)
                task = json.loads(state.read_bytes())["tasks"][0]
                self.assertEqual(task["status"], "VERIFYING")
                recorded = task["modelUsageReceipt"]
                self.assertEqual(recorded["usage"], usage)
                validation = recorded["validation"]
                self.assertEqual(validation["status"], "PASS")
                fields = ["billableTokens", *missing] if usage.get("billableTokens") is None else missing
                self.assertEqual(validation["warnings"], [{"code": "model-usage-unavailable", "fields": fields}])

    def test_token_warnings_do_not_waive_other_failures(self) -> None:
        forged = {"warnings": [{"code": "model-usage-token-overrun"}]}
        for tokens, limit, extra, version in (
            (True, 0, {}, WORKFLOW_STATE_V7), (-1, 0, {}, WORKFLOW_STATE_V7),
            (120001, True, {}, WORKFLOW_STATE_V7), (120001, -1, {}, WORKFLOW_STATE_V7),
            (120001, 100, {"sddTier": "S2"}, WORKFLOW_STATE_V7),
            (120001, 100, {**forged, "usage": {"billableTokens": 120001, "toolCalls": 2}}, WORKFLOW_STATE_V7),
            (120001, 100, {**forged, "routeDecisionDigest": "8" * 64}, WORKFLOW_STATE_V7),
            (120001, 100, {**forged, "attestation": {"source": "host", "status": "MISSING"}}, WORKFLOW_STATE_V7),
            (120001, None, {}, WORKFLOW_STATE_V3),
        ):
            with self.subTest(tokens=tokens, limit=limit, extra=extra), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state, args, _, _ = self._usage_attempt(root, tokens, ceiling=limit, extra=extra, version=version)
                events = root / "events.jsonl"
                before = state.read_bytes(), events.read_bytes()
                with self.assertRaises(LifecycleError):
                    commit_task_result(state, **args)
                self.assertEqual((state.read_bytes(), events.read_bytes()), before)

    def test_independent_risk_or_strategy_overrun_does_not_change_route_status(self) -> None:
        from agent_lifecycle.workflow.risk_execution_gate import validate_attempt_risk_usage

        for binding in ("attemptRiskExecutionProfile", "attemptExecutionStrategy"):
            with self.subTest(binding=binding), tempfile.TemporaryDirectory() as tmp:
                state, args, receipt, _ = self._usage_attempt(Path(tmp), 101, binding=binding)
                with self.assertRaises(LifecycleError):
                    validate_attempt_risk_usage(json.loads(state.read_bytes())["tasks"][0], receipt)
                reply = commit_task_result(state, **args)
                self.assertEqual(reply["tasks"][0]["usageWarningCodes"],
                                 ["model-usage-token-overrun", "model-usage-unavailable"])
                task = json.loads(state.read_bytes())["tasks"][0]
                self.assertEqual(task["status"], "VERIFYING")
                self.assertEqual(task["modelUsageReceipt"]["validation"]["status"], "PASS")
                risk = task["modelUsageReceipt"]["riskValidation"]
                digest = risk.pop("validationDigest")
                self.assertEqual(digest, canonical_digest(risk))
                self.assertEqual(risk["status"], "FAIL")
                self.assertEqual(risk["warnings"][0]["checks"], [
                    {"id": "risk-cap-billableTokens", "value": 101, "limit": 100, "status": "FAIL"}
                ])

    def test_commit_result_rejects_model_usage_receipt_lineage_drift(self) -> None:
        # NEG-R03-08 Usage Receipt Drift
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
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
            result_path = "work/WS-01/attempt-1/task-result.json"
            usage_path = "work/WS-01/attempt-1/model-usage-receipt.json"
            receipt = _model_usage_receipt(route)
            receipt["taskId"] = "WS-OTHER"
            write_json_create(root / result_path, _result(attempt=1))
            write_json_create(root / usage_path, receipt)

            with self.assertRaises(LifecycleError) as raised:
                commit_task_result(
                    state_path,
                    task_id="WS-01",
                    operation_id="result-op",
                    expected_revision=2,
                    source_revision="source",
                    result_path=result_path,
                    model_usage_receipt_path=usage_path,
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "model-usage-lineage-mismatch")

    def test_commit_result_rejects_stale_attempt_baseline_without_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _result(attempt=1)
            result["changeSet"]["baselineSha"] = "older-source"
            write_json_create(root / result_path, result)

            with self.assertRaises(LifecycleError) as raised:
                commit_task_result(
                    state_path,
                    task_id="WS-01",
                    operation_id="result-op",
                    expected_revision=2,
                    source_revision="source",
                    result_path=result_path,
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "task-result-stale-baseline")

    def test_commit_result_accepts_stale_attempt_baseline_with_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _result(attempt=1)
            result["changeSet"]["baselineSha"] = "older-source"
            result["reconciliationReceipt"] = {
                "schemaVersion": "agent-baseline-reconciliation-receipt.v1",
                "status": "PASS",
                "taskId": "WS-01",
                "attempt": 1,
                "expectedBaseRevision": "source",
                "actualBaseRevision": "older-source",
                "evidenceIds": ["EV-RECONCILIATION"],
            }
            write_json_create(root / result_path, result)

            payload = commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-op",
                expected_revision=2,
                source_revision="source",
                result_path=result_path,
                reason="done",
            )

            task = next(item for item in payload["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["status"], "VERIFYING")

    def test_commit_result_rejects_failed_command_as_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _result(attempt=1)
            result["commands"] = [{"id": "verify", "command": "python -m unittest", "exitCode": 1}]
            write_json_create(root / result_path, result)

            with self.assertRaises(LifecycleError) as raised:
                commit_task_result(
                    state_path,
                    task_id="WS-01",
                    operation_id="result-op",
                    expected_revision=2,
                    source_revision="source",
                    result_path=result_path,
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "task-result-failed-command")

    def test_accept_task_rejects_unowned_changed_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _result(attempt=1)
            result["changedFiles"] = ["docs/out-of-scope.md"]
            result["itemOutcomes"][0]["changedFiles"] = ["docs/out-of-scope.md"]
            write_json_create(root / result_path, result)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-op",
                expected_revision=2,
                source_revision="source",
                result_path=result_path,
                reason="done",
            )
            review_path = "work/WS-01/attempt-1/task-review.json"
            review = _review(attempt=1, result_hash=canonical_digest(result))
            write_json_create(root / review_path, review)

            with self.assertRaises(LifecycleError) as raised:
                accept_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="accept-op",
                    expected_revision=3,
                    review_path=review_path,
                    reason="accepted",
                )

            self.assertEqual(raised.exception.code, "task-ownership-violation")

    def test_start_task_rejects_contradictory_forbidden_declaration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["writePolicy"] = {"forbiddenWrites": [".git"], "readOnly": []}
            state["tasks"][0]["writes"] = ["src", ".git"]
            _write_canonical_fixture(state_path, state)
            before = state_path.read_bytes()
            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-op",
                    expected_revision=1,
                    source_revision="source",
                    reason="launch",
                )
            self.assertEqual(raised.exception.code, "ambiguous-authority-path")
            self.assertEqual(state_path.read_bytes(), before)
            self.assertFalse((root / "events.jsonl").exists())
            self.assertFalse((root / "work").exists())

    def test_start_guards_full_state_inventory_before_attempt_allocation(self) -> None:
        for scope in (
            "global-readOnly",
            "global-forbiddenWrites",
            "global-leadOwned",
            "task-readOnly",
            "task-forbiddenWrites",
            "task-leadOwned",
            "competing-writer",
        ):
            for aliases in (True, None):
                with self.subTest(scope=scope, aliases=aliases), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    state["tasks"][0]["writes"] = ["Private/file.py"]
                    if scope == "competing-writer":
                        state["tasks"].append({**state["tasks"][0], "id": "WS-02", "writes": ["private/file.py"]})
                    else:
                        owner, field = scope.split("-", 1)
                        target = state.setdefault("writePolicy", {}) if owner == "global" else state["tasks"][0]
                        target[field] = (
                            [{"path": "private", "reason": "controller"}] if field == "leadOwned" else ["private"]
                        )
                    _write_canonical_fixture(state_path, state)
                    before = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

                    # The native missing-name route must fail closed. The deterministic
                    # alias route qualifies caller propagation independently of host case rules.
                    def compare(anchor, _parent, _left, _right, *, expected_root=root):
                        self.assertEqual(anchor, expected_root.resolve())
                        return True

                    policy = (
                        patch("agent_lifecycle.contracts.ownership_paths._same_filesystem_name", side_effect=compare)
                        if aliases
                        else nullcontext()
                    )
                    with (
                        policy,
                        patch("agent_lifecycle.workflow.task_start.next_available_attempt") as allocate,
                        self.assertRaises(LifecycleError) as raised,
                    ):
                        start_task(
                            state_path,
                            task_id="WS-01",
                            operation_id="guard-op",
                            expected_revision=1,
                            source_revision="source",
                            reason="guard",
                        )
                    self.assertEqual(
                        raised.exception.code,
                        "ambiguous-authority-path" if aliases else "filesystem-policy-unavailable",
                    )
                    allocate.assert_not_called()
                    self.assertEqual(
                        {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}, before
                    )
                    self.assertFalse((root / "work").exists())

    def test_accept_task_rejects_adopted_state_without_write_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Legacy adoption lacks the full authority bundle required before v7 result commit.
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V3)
            from tests.workflow import test_plan_adoption as authority_fixture

            manifest_path = authority_fixture._write_authority_bundle(root)
            frozen_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["planDigest"] = canonical_digest(frozen_manifest)
            state["planRevision"] = frozen_manifest["planRevision"]
            state["manifestPath"] = "plans/package/plan.manifest.json"
            state["packetSet"] = {"path": "plans/package/workflow/task-packets/index.json"}
            state["tasks"][0].pop("writes", None)
            _write_canonical_fixture(state_path, state)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision="source",
                reason="launch",
            )
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _result(attempt=1)
            result["planDigest"] = state["planDigest"]
            write_json_create(root / result_path, result)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-op",
                expected_revision=2,
                source_revision="source",
                result_path=result_path,
                reason="done",
            )
            review_path = "work/WS-01/attempt-1/task-review.json"
            review = _review(attempt=1, result_hash=canonical_digest(result))
            review["planDigest"] = state["planDigest"]
            write_json_create(root / review_path, review)

            with self.assertRaises(LifecycleError) as raised:
                accept_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="accept-op",
                    expected_revision=3,
                    review_path=review_path,
                    reason="accepted",
                )

            self.assertEqual(raised.exception.code, "task-write-scope-missing")

    def test_start_task_rejects_critical_review_downgrade_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = _write_state(Path(tmp), phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            route = _model_route()
            route["modelClass"] = "local-compact"
            route["criticalReview"] = True
            _set_task_model_route(state_path, route)

            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-op",
                    expected_revision=1,
                    source_revision="source",
                    reason="launch",
                )

            self.assertEqual(raised.exception.code, "model-route-critical-downgrade")

    def test_rework_opens_second_fresh_attempt_and_preserves_first_artifacts(self) -> None:
        for schema, phase in ((WORKFLOW_STATE_V3, "REMEDIATING"), (WORKFLOW_STATE_V7, "RUNNING")):
            with self.subTest(schema=schema):
                self._check_fresh_attempt(schema, phase)

    def _check_fresh_attempt(self, schema: str, phase: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=schema)
            source_revision = _initialize_managed_git_state(root, state_path)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-1",
                expected_revision=1,
                source_revision=source_revision,
                reason="first attempt",
            )
            (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
            result_1_path = "work/WS-01/attempt-1/task-result.json"
            result_1 = _fresh_result(root, state_path, attempt=1)
            write_json_create(root / result_1_path, result_1)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-1",
                expected_revision=2,
                source_revision=source_revision,
                result_path=result_1_path,
                reason="first result",
            )
            review_1_path = "work/WS-01/attempt-1/task-review.json"
            first_evidence = load_state(state_path)["tasks"][0].get("resultChangeSetEvidence")
            review_1 = _review(plan_digest=json.loads(state_path.read_text(encoding="utf-8"))["planDigest"], attempt=1, result_hash=canonical_digest(result_1))
            review_1["taskPacketHash"] = result_1["taskPacketHash"]
            review_1["verdict"] = "REWORK"
            review_1["findings"] = [
                {"id": "F-REWORK-1", "severity": "HIGH", "status": "open", "message": "revise implementation"}
            ]
            write_json_create(root / review_1_path, review_1)
            result_1_bytes = (root / result_1_path).read_bytes()
            review_1_bytes = (root / review_1_path).read_bytes()

            rework_payload = rework_task(
                state_path,
                task_id="WS-01",
                operation_id="rework-1",
                expected_revision=3,
                source_revision=source_revision,
                review_path=review_1_path,
                finding_ids=["F-REWORK-1"],
                reason="independent review requested rework",
            )
            self.assertEqual(rework_payload["phase"], phase)
            self.assertEqual(rework_payload["nextAction"]["type"], "launch-tasks")
            with self.assertRaises(LifecycleError) as replayed:
                rework_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="rework-1",
                    expected_revision=4,
                    source_revision=source_revision,
                    review_path=review_1_path,
                    finding_ids=["F-REWORK-1"],
                    reason="duplicate",
                )
            self.assertEqual(replayed.exception.code, "duplicate-operation")
            replay_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(replay_state["tasks"][0]["attemptHistory"]), 1)

            started = start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-2",
                expected_revision=4,
                source_revision=source_revision,
                reason="second attempt",
            )
            self.assertEqual(next(item for item in started["tasks"] if item["id"] == "WS-01")["attempt"], 2)
            self.assertEqual((root / result_1_path).read_bytes(), result_1_bytes)
            self.assertEqual((root / review_1_path).read_bytes(), review_1_bytes)

            (root / "src/example.py").write_text("value = 3\n", encoding="utf-8")
            result_2_path = "work/WS-01/attempt-2/task-result.json"
            result_2 = _fresh_result(root, state_path, attempt=2)
            write_json_create(root / result_2_path, result_2)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-2",
                expected_revision=5,
                source_revision=source_revision,
                result_path=result_2_path,
                reason="fresh second result",
            )
            review_2_path = "work/WS-01/attempt-2/task-review.json"
            review_2 = _review(plan_digest=json.loads(state_path.read_text(encoding="utf-8"))["planDigest"], attempt=2, result_hash=canonical_digest(result_2))
            review_2["taskPacketHash"] = result_2["taskPacketHash"]
            write_json_create(root / review_2_path, review_2)
            accepted = accept_task(
                state_path,
                task_id="WS-01",
                operation_id="accept-2",
                expected_revision=6,
                review_path=review_2_path,
                reason="accepted",
            )

            self.assertEqual(next(item for item in accepted["tasks"] if item["id"] == "WS-01")["status"], "ACCEPTED")
            stored = json.loads(state_path.read_text(encoding="utf-8"))
            task = next(item for item in stored["tasks"] if item["id"] == "WS-01")
            self.assertEqual(task["status"], "ACCEPTED")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(state["tasks"][0]["attemptHistory"]), 1)
            history = state["tasks"][0]["attemptHistory"][0]
            if schema == WORKFLOW_STATE_V7:
                self.assertIsNotNone(first_evidence)
                self.assertEqual(history["resultChangeSetEvidence"], first_evidence)
                self.assertNotEqual(task["resultChangeSetEvidence"], first_evidence)
            self.assertEqual(history["runId"], state["runId"])
            self.assertEqual(history["taskId"], "WS-01")
            self.assertEqual(history["planRevision"], state["planRevision"])
            self.assertEqual(history["planDigest"], state["planDigest"])
            self.assertEqual(history["sourceRevision"], state["sourceRevision"])
            self.assertEqual(state["tasks"][0]["remediationFindingIds"], [])

    def test_rework_rejects_unknown_finding_without_state_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root)
            before_state = state_path.read_bytes()
            before_events = (root / "events.jsonl").read_bytes()

            with self.assertRaises(LifecycleError) as raised:
                rework_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="rework-mismatch",
                    expected_revision=3,
                    source_revision="source",
                    review_path=review_path,
                    finding_ids=["F-UNKNOWN"],
                    reason="invalid finding",
                )

            self.assertEqual(raised.exception.code, "task-rework-finding-mismatch")
            self.assertEqual(state_path.read_bytes(), before_state)
            self.assertEqual((root / "events.jsonl").read_bytes(), before_events)

    def test_rework_requires_every_open_finding_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(
                root,
                finding_ids=("F-REWORK-1", "F-REWORK-2"),
            )

            with self.assertRaises(LifecycleError) as raised:
                rework_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="rework-incomplete-findings",
                    expected_revision=3,
                    source_revision="source",
                    review_path=review_path,
                    finding_ids=["F-REWORK-1"],
                    reason="incomplete finding set",
                )

            self.assertEqual(raised.exception.code, "task-rework-finding-mismatch")
            self.assertEqual(raised.exception.details["omitted"], ["F-REWORK-2"])

    def test_rework_rejects_worker_self_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root, reviewer_id="worker")

            with self.assertRaises(LifecycleError) as raised:
                rework_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="rework-self-review",
                    expected_revision=3,
                    source_revision="source",
                    review_path=review_path,
                    finding_ids=["F-REWORK-1"],
                    reason="self review",
                )

            self.assertEqual(raised.exception.code, "task-review-self-certification")

    def test_rework_rejects_non_integer_task_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # v3 checks malformed attempts in history validation; v7 rejects them at load.
            state_path, review_path = _prepare_rework_review(root, schema_version=WORKFLOW_STATE_V3)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["attempt"] = "1"
            _write_canonical_fixture(state_path, state)

            with self.assertRaises(LifecycleError) as raised:
                rework_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="rework-invalid-attempt",
                    expected_revision=3,
                    source_revision="source",
                    review_path=review_path,
                    finding_ids=["F-REWORK-1"],
                    reason="invalid attempt",
                )

            self.assertEqual(raised.exception.code, "task-attempt-history-invalid")

    def test_rework_rejects_exhausted_attempt_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root, occupy_first=True)

            with self.assertRaises(LifecycleError) as raised:
                rework_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="rework-exhausted",
                    expected_revision=3,
                    source_revision="source",
                    review_path=review_path,
                    finding_ids=["F-REWORK-1"],
                    reason="no attempts remain",
                )

            self.assertEqual(raised.exception.code, "task-attempt-budget-exhausted")

    def test_rework_rejects_active_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Only legacy rework requires all siblings to be inactive.
            state_path, review_path = _prepare_rework_review(root, schema_version=WORKFLOW_STATE_V3)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            sibling = {**state["tasks"][0], "id": "WS-02", "status": "RUNNING", "attemptHistory": []}
            state["tasks"].append(sibling)
            _write_canonical_fixture(state_path, state)

            with self.assertRaises(LifecycleError) as raised:
                rework_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="rework-sibling",
                    expected_revision=3,
                    source_revision="source",
                    review_path=review_path,
                    finding_ids=["F-REWORK-1"],
                    reason="sibling active",
                )

            self.assertEqual(raised.exception.code, "task-rework-active-sibling")

    def test_start_rework_attempt_rejects_tampered_history_lineage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root)
            rework_task(
                state_path,
                task_id="WS-01",
                operation_id="rework-history",
                expected_revision=3,
                source_revision="source",
                review_path=review_path,
                finding_ids=["F-REWORK-1"],
                reason="rework",
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["attemptHistory"][0]["sourceRevision"] = "different-source"
            _write_canonical_fixture(state_path, state)

            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-after-tamper",
                    expected_revision=4,
                    source_revision="source",
                    reason="start",
                )

            self.assertEqual(raised.exception.code, "task-attempt-history-lineage-mismatch")

    def test_start_rework_attempt_rejects_nonconsecutive_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root)
            rework_task(
                state_path,
                task_id="WS-01",
                operation_id="rework-history-attempt",
                expected_revision=3,
                source_revision="source",
                review_path=review_path,
                finding_ids=["F-REWORK-1"],
                reason="rework",
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["attemptHistory"][0]["attempt"] = 2
            state["tasks"][0]["attempt"] = 2
            _write_canonical_fixture(state_path, state)

            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-after-history-gap",
                    expected_revision=4,
                    source_revision="source",
                    reason="start",
                )

            self.assertEqual(raised.exception.code, "task-attempt-history-invalid")

    def test_start_rework_attempt_rejects_changed_archived_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path, review_path = _prepare_rework_review(root)
            rework_task(
                state_path,
                task_id="WS-01",
                operation_id="rework-artifact",
                expected_revision=3,
                source_revision="source",
                review_path=review_path,
                finding_ids=["F-REWORK-1"],
                reason="rework",
            )
            with (root / review_path).open("ab") as stream:
                stream.write(b" ")

            with self.assertRaises(LifecycleError) as raised:
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="start-after-artifact-change",
                    expected_revision=4,
                    source_revision="source",
                    reason="start",
                )

            self.assertEqual(raised.exception.code, "archived-artifact-changed")

    def test_managed_task_result_rejects_snapshot_created_before_code_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=WORKFLOW_STATE_V7)
            source_revision = _initialize_managed_git_state(root, state_path)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-op",
                expected_revision=1,
                source_revision=source_revision,
                reason="launch",
            )
            (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
            stale = _fresh_result(root, state_path, attempt=1)
            (root / "src/example.py").write_text("value = 3\n", encoding="utf-8")
            result_path = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / result_path, stale)

            with self.assertRaises(LifecycleError) as raised:
                commit_task_result(
                    state_path,
                    task_id="WS-01",
                    operation_id="result-op",
                    expected_revision=2,
                    source_revision=source_revision,
                    result_path=result_path,
                    reason="stale result",
                )

            self.assertEqual(raised.exception.code, "task-result-stale-snapshot")

    def test_managed_acceptance_allows_disjoint_changes_owned_by_another_plan_task(self) -> None:
        from agent_lifecycle.workflow import start_execution

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="READY", max_attempts=2, schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"].append(
                {
                    **state["tasks"][0],
                    "id": "WS-00",
                    "status": "ACCEPTED",
                    "attempt": 1,
                    "writes": ["docs"],
                    "attemptHistory": [],
                }
            )
            _write_canonical_fixture(state_path, state)
            source_revision = _initialize_managed_git_state(root, state_path)
            # Keep generated workflow storage out of the managed fixture's source change set.
            with (root / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
                exclude.write(f'\n/{state["storage"]["root"]}/\n')
            # Establish the native journal before launching beside the accepted task.
            start_execution(
                state_path,
                operation_id="run-owned",
                expected_revision=1,
                source_revision=source_revision,
                reason="fixture",
            )
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-owned",
                expected_revision=2,
                source_revision=source_revision,
                reason="launch",
            )
            (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
            prior = root / "docs/prior-task.md"
            prior.parent.mkdir(parents=True)
            prior.write_text("accepted prior task\n", encoding="utf-8")
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _fresh_result(root, state_path, attempt=1)
            write_json_create(root / result_path, result)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-owned",
                expected_revision=3,
                source_revision=source_revision,
                result_path=result_path,
                reason="done",
            )
            review_path = "work/WS-01/attempt-1/task-review.json"
            write_json_create(root / review_path, _review(plan_digest=json.loads(state_path.read_text(encoding="utf-8"))["planDigest"], attempt=1, result_hash=canonical_digest(result)))

            accepted = accept_task(
                state_path,
                task_id="WS-01",
                operation_id="accept-owned",
                expected_revision=4,
                review_path=review_path,
                reason="accepted",
            )

            self.assertEqual(next(item for item in accepted["tasks"] if item["id"] == "WS-01")["status"], "ACCEPTED")
            stored = load_state(state_path)
            task = next(item for item in stored["tasks"] if item["id"] == "WS-01")
            ownership = task_evidence(root, stored, task, "ownershipReceipt")
            categories = {entry["path"]: entry["category"] for entry in ownership["entries"]}
            self.assertEqual(categories["src/example.py"], "task-owned")
            self.assertEqual(categories["docs/prior-task.md"], "plan-owned")

    def test_managed_acceptance_allows_adopted_lead_owned_controller_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=WORKFLOW_STATE_V7)
            source_revision = _initialize_managed_git_state(root, state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            # Keep generated workflow storage out of the managed fixture's source change set.
            with (root / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
                exclude.write(f'\n/{state["storage"]["root"]}/\n')
            state["writePolicy"] = {
                "forbiddenWrites": [],
                "readOnly": [],
                "leadOwned": [
                    {"path": "plans/package", "reason": "plan authority"},
                    {"path": "runtime/package", "reason": "runtime evidence"},
                ],
            }
            _write_canonical_fixture(state_path, state)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-lead-owned",
                expected_revision=1,
                source_revision=source_revision,
                reason="launch",
            )
            (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
            for path in (root / "plans/package/plan.md", root / "runtime/package/evidence.json"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("controller-owned\n", encoding="utf-8")
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _fresh_result(root, state_path, attempt=1)
            write_json_create(root / result_path, result)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-lead-owned",
                expected_revision=2,
                source_revision=source_revision,
                result_path=result_path,
                reason="done",
            )
            review_path = "work/WS-01/attempt-1/task-review.json"
            write_json_create(root / review_path, _review(plan_digest=json.loads(state_path.read_text(encoding="utf-8"))["planDigest"], attempt=1, result_hash=canonical_digest(result)))

            accepted = accept_task(
                state_path,
                task_id="WS-01",
                operation_id="accept-lead-owned",
                expected_revision=3,
                review_path=review_path,
                reason="accepted",
            )

            self.assertEqual(next(item for item in accepted["tasks"] if item["id"] == "WS-01")["status"], "ACCEPTED")
            stored = load_state(state_path)
            task = next(item for item in stored["tasks"] if item["id"] == "WS-01")
            ownership = task_evidence(root, stored, task, "ownershipReceipt")
            categories = {entry["path"]: entry["category"] for entry in ownership["entries"]}
            self.assertEqual(categories["plans/package/plan.md"], "lead-owned")
            self.assertEqual(categories["runtime/package/evidence.json"], "lead-owned")
            self.assertEqual(task["writes"], ["src"])

    def test_managed_result_keeps_blocking_policy_ahead_of_lead_owned(self) -> None:
        for policy_key, expected_category in (("forbiddenWrites", "forbidden"), ("readOnly", "read-only")):
            with self.subTest(policy_key=policy_key), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=WORKFLOW_STATE_V7)
                source_revision = _initialize_managed_git_state(root, state_path)
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["writePolicy"] = {
                    "forbiddenWrites": [],
                    "readOnly": [],
                    "leadOwned": [{"path": "controller", "reason": "controller authority"}],
                }
                state["writePolicy"][policy_key] = ["controller/protected"]
                _write_canonical_fixture(state_path, state)
                start_task(
                    state_path,
                    task_id="WS-01",
                    operation_id=f"start-{expected_category}",
                    expected_revision=1,
                    source_revision=source_revision,
                    reason="launch",
                )
                (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
                protected = root / "controller/protected/value.txt"
                protected.parent.mkdir(parents=True, exist_ok=True)
                protected.write_text("must block\n", encoding="utf-8")
                result_path = "work/WS-01/attempt-1/task-result.json"
                result = _fresh_result(root, state_path, attempt=1)
                write_json_create(root / result_path, result)
                before = state_path.read_bytes()
                events_before = (root / "events.jsonl").read_bytes()
                with self.assertRaises(LifecycleError) as raised:
                    commit_task_result(
                        state_path,
                        task_id="WS-01",
                        operation_id=f"result-{expected_category}",
                        expected_revision=2,
                        source_revision=source_revision,
                        result_path=result_path,
                        reason="done",
                    )
                self.assertEqual(raised.exception.code, "task-ownership-violation")
                self.assertEqual(state_path.read_bytes(), before)
                self.assertEqual((root / "events.jsonl").read_bytes(), events_before)

    def test_managed_acceptance_rejects_unowned_repository_change(self) -> None:
        self._check_unowned_change("outside.txt")

    def test_managed_acceptance_rejects_ignored_unowned_change(self) -> None:
        self._check_unowned_change("work/consumer-note.txt")

    def _check_unowned_change(self, note: str) -> None:
        from agent_lifecycle.audit.implementation import build_implementation_audit_report

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", max_attempts=2, schema_version=WORKFLOW_STATE_V7)
            source_revision = _initialize_managed_git_state(root, state_path)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="start-unowned",
                expected_revision=1,
                source_revision=source_revision,
                reason="launch",
            )
            (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
            (root / note).write_text("unowned\n", encoding="utf-8")
            result_path = "work/WS-01/attempt-1/task-result.json"
            result = _fresh_result(root, state_path, attempt=1)
            write_json_create(root / result_path, result)
            commit_task_result(
                state_path,
                task_id="WS-01",
                operation_id="result-unowned",
                expected_revision=2,
                source_revision=source_revision,
                result_path=result_path,
                reason="done",
            )
            review_path = "work/WS-01/attempt-1/task-review.json"
            review = _review(plan_digest=result["planDigest"], attempt=1, result_hash=canonical_digest(result))
            review["taskPacketHash"] = result["taskPacketHash"]
            write_json_create(root / review_path, review)

            journal = root / "events.jsonl"
            before = state_path.read_bytes(), journal.read_bytes()
            report = build_implementation_audit_report(
                manifest_path=root / json.loads(before[0])["manifestPath"],
                state_path=state_path,
                task_id="WS-01",
                result_path=result_path,
                review_path=review_path,
            )
            self.assertIn(note, report["result"]["changedFiles"])
            self.assertIn("implementation-write-scope-violation", {row["code"] for row in report["findings"]})
            with self.assertRaises(LifecycleError) as raised:
                accept_task(
                    state_path,
                    task_id="WS-01",
                    operation_id="accept-unowned",
                    expected_revision=3,
                    review_path=review_path,
                    reason="accepted",
                )

            self.assertEqual(raised.exception.code, "task-ownership-violation")
            self.assertEqual(before, (state_path.read_bytes(), journal.read_bytes()))
            (root / note).unlink()
            accept_task(
                state_path,
                task_id="WS-01",
                operation_id="accept-clean",
                expected_revision=3,
                review_path=review_path,
                reason="accepted",
            )
            self.assertEqual(json.loads(state_path.read_bytes())["tasks"][0]["status"], "ACCEPTED")


if __name__ == "__main__":
    unittest.main()


class ProtectedRenameTransactionTests(unittest.TestCase):
    def test_protected_rename_blocks_ownership_and_task_result_without_mutation(self) -> None:
        from agent_lifecycle.audit.ownership import build_ownership_report_from_manifest
        from agent_lifecycle.changesets import changed_files

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="RUNNING", schema_version=WORKFLOW_STATE_V7)
            source_revision = _initialize_managed_git_state(root, state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["writePolicy"] = {"forbiddenWrites": ["src/example.py"]}
            _write_canonical_fixture(state_path, state)
            start_task(
                state_path,
                task_id="WS-01",
                operation_id="rename-start",
                expected_revision=1,
                source_revision=source_revision,
                reason="launch",
            )
            (root / "src/example.py").rename(root / "src/allowed.py")
            changed = changed_files(root, base=source_revision)
            self.assertIn("src/example.py", changed)
            self.assertIn("src/allowed.py", changed)
            report = build_ownership_report_from_manifest(
                {"forbiddenWrites": ["src/example.py"], "workstreams": [{"id": "WS-01", "writes": ["src"]}]},
                changed,
                repository_root=root,
            )
            self.assertEqual(
                next(entry for entry in report["entries"] if entry["path"] == "src/example.py")["category"], "forbidden"
            )
            result = _fresh_result(root, state_path, attempt=1)
            result_path = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / result_path, result)
            before = {
                p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*")
                if p.is_file() and ".git" not in p.parts
            }
            with self.assertRaises(LifecycleError) as raised:
                commit_task_result(
                    state_path,
                    task_id="WS-01",
                    operation_id="rename-result",
                    expected_revision=2,
                    source_revision=source_revision,
                    result_path=result_path,
                    reason="reject protected source",
                )
            self.assertEqual(raised.exception.code, "task-ownership-violation")
            self.assertEqual(
                {
                    p.relative_to(root).as_posix(): p.read_bytes()
                    for p in root.rglob("*")
                    if p.is_file() and ".git" not in p.parts
                },
                before,
            )


class R1054OptionalTaskTests(unittest.TestCase):
    def test_last_required_acceptance_waits_for_running_and_verifying_optional(self):
        from agent_lifecycle.workflow.task_transitions import _mark_task_accepted
        for active in ('RUNNING','VERIFYING'):
            with self.subTest(optionalStatus=active):
                required={'id':'A','required':True,'status':'VERIFYING','dependsOn':[]};optional={'id':'B','required':False,'status':active,'dependsOn':[]}
                state={'schemaVersion':'agent-workflow-state.v4','phase':'RUNNING','tasks':[required,optional]}
                review={'reviewId':'review','reviewer':{'id':'reviewer','runId':'separate','surface':'host'},'verdict':'PASS'}
                _mark_task_accepted(state,required,review,{},'accepted');self.assertEqual(state['phase'],'RUNNING');self.assertEqual(optional['status'],active)
                _mark_task_accepted(state,optional,review,{},'accepted');self.assertEqual(state['phase'],'FINAL_AUDIT')
    def test_optional_ready_does_not_block_required_completion(self):
        from agent_lifecycle.workflow.task_transitions import _mark_task_accepted
        required={'id':'A','required':True,'status':'VERIFYING','dependsOn':[]};optional={'id':'B','required':False,'status':'READY','dependsOn':[]};state={'schemaVersion':'agent-workflow-state.v4','phase':'RUNNING','tasks':[required,optional]}
        _mark_task_accepted(state,required,{'reviewId':'review','reviewer':{'id':'reviewer','runId':'separate','surface':'host'},'verdict':'PASS'},{},'accepted')
        self.assertEqual(state['phase'],'FINAL_AUDIT')
