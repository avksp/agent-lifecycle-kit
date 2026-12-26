"""Expired attempts retain honest results without becoming accepted work."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts import LifecycleError, canonical_digest, write_json_create
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3
from agent_lifecycle.workflow import accept_task, commit_task_result, start_task, status
from agent_lifecycle.workflow.continuation import continue_workflow
from agent_lifecycle.workflow.source_usage_prepare import prepare_source_receipt
from agent_lifecycle.workflow.state import require_current_authorization
from agent_lifecycle.workflow.task_outcomes import apply_task_review_outcome

from .helpers import _fresh_result, _initialize_managed_git_state, _review, _write_plan_bundle, _write_state


class IncompleteAttemptRecoveryTests(unittest.TestCase):
    def setUp(self):
        original_tempdir = tempfile.tempdir
        isolated = tempfile.TemporaryDirectory()
        self.addCleanup(isolated.cleanup)
        git_templates = Path(isolated.name) / "git-templates"
        git_templates.mkdir()
        patcher = patch.dict(os.environ, {
            "HOME": isolated.name,
            "TMPDIR": isolated.name,
            "GIT_TEMPLATE_DIR": str(git_templates),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        tempfile.tempdir = None
        self.addCleanup(setattr, tempfile, "tempdir", original_tempdir)

    def prepare(self, root: Path):
        _write_plan_bundle(root)
        state_path = _write_state(root, phase="RUNNING", max_attempts=3, schema_version=WORKFLOW_STATE_V3)
        revision = _initialize_managed_git_state(root, state_path, max_attempts=3)
        state = json.loads(state_path.read_text())
        manifest_path = "plans/package/plan.manifest.json"
        manifest = json.loads((root / manifest_path).read_text())
        lock_path = root / "plans/package/.agent-plan/package/plan.lock.json"
        index = json.loads((root / "plans/package/workflow/task-packets/index.json").read_text())
        state.update(schemaVersion="agent-workflow-state.v4", operationLedger={}, packageRoot=".",
                     runDeadlineAt="2020-01-02T00:00:00Z", manifestPath=manifest_path,
                     planRevision=manifest["planRevision"], planDigest=canonical_digest(manifest),
                     packetSet={"manifestDigest": index["manifestDigest"],
                                "packetSetHash": index["packetSetHash"],
                                "planLockSha256": hashlib.sha256(lock_path.read_bytes()).hexdigest()})
        task = state["tasks"][0]
        task.update(status="RUNNING", attempt=1, attemptBaseRevision=revision,
                    attemptStartedAt="2020-01-01T00:00:00Z", attemptDeadlineAt="2020-01-01T01:00:00Z",
                    usageTotals={"iterations": 1, "reportedTokens": 1234, "toolCalls": 2})
        state_path.write_text(json.dumps(state))
        (root / "src/example.py").write_text("value = 2\n")
        result = _fresh_result(root, state_path, attempt=1)
        result["planDigest"] = state["planDigest"]
        result["itemOutcomes"][0]["status"] = "INCOMPLETE"
        result["summary"] = "Attempt expired; partial changes retained, acceptance not established."
        result["blocker"] = {"code": "ATTEMPT_DEADLINE_EXPIRED", "reason": "Original deadline expired",
                             "scope": "task", "recoveryRoute": "task-review", "taskId": "WS-01", "attempt": 1}
        return state_path, revision, result

    def review(self, result):
        review = _review(attempt=1, result_hash=canonical_digest(result))
        review["planDigest"] = result["planDigest"]
        return review

    def commit(self, root, path, revision, result):
        result_path = "work/WS-01/attempt-1/task-result.json"
        write_json_create(root / result_path, result)
        return commit_task_result(path, task_id="WS-01", operation_id="record-incomplete", expected_revision=1,
                                  source_revision=revision, result_path=result_path, reason="Preserve expired attempt")

    def test_incomplete_result_can_be_reviewed_and_blocked_without_clock_or_cost_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, result = self.prepare(root)
            before = json.loads(path.read_text())
            self.commit(root, path, revision, result)
            committed = json.loads(path.read_text())
            self.assertEqual(committed["tasks"][0]["status"], "VERIFYING")
            review = self.review(result)
            review.update(verdict="BLOCKED", blocker=result["blocker"], summary="Incomplete attempt is blocked")
            write_json_create(root / "work/WS-01/attempt-1/task-review.json", review)
            apply_task_review_outcome(path, task_id="WS-01", operation_id="block-incomplete", expected_revision=2,
                                      source_revision=revision, review_path="work/WS-01/attempt-1/task-review.json",
                                      reason="Retain incomplete result")
            after = json.loads(path.read_text())
            self.assertEqual(after["tasks"][0]["status"], "BLOCKED")
            self.assertEqual(after["tasks"][0]["attempt"], 1)
            self.assertEqual(after["runDeadlineAt"], before["runDeadlineAt"])
            for key in ["attemptStartedAt", "attemptDeadlineAt", "attemptHistory", "usageTotals"]:
                self.assertEqual(after["tasks"][0][key], before["tasks"][0][key])
            self.assertEqual(after["budgets"], before["budgets"])
            self.assertEqual(after["tasks"][0]["result"]["sha256"], canonical_digest(result))

    def test_non_accepting_failed_command_is_retained_but_cannot_be_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, result = self.prepare(root)
            result["commands"] = [{"id": "affected-check", "status": "FAIL", "exitCode": 1}]
            self.commit(root, path, revision, result)
            write_json_create(root / "work/WS-01/attempt-1/task-review.json",
                              self.review(result))
            before = path.read_bytes()
            with self.assertRaises(LifecycleError) as raised:
                accept_task(path, task_id="WS-01", operation_id="invalid-accept", expected_revision=2,
                            review_path="work/WS-01/attempt-1/task-review.json", reason="must refuse")
            self.assertEqual(raised.exception.code, "task-result-not-acceptable")
            self.assertEqual(path.read_bytes(), before)

    def test_invalid_or_missing_recovery_marker_never_commits(self):
        variants = {
            "no-marker": lambda r: r.update(blocker=None),
            "empty-blocker": lambda r: r.update(blocker={}),
            "scalar-blocker": lambda r: r.update(blocker="blocked"),
            "wrong-task": lambda r: r["blocker"].update(taskId="other"),
            "wrong-attempt": lambda r: r["blocker"].update(attempt=2),
            "bad-route": lambda r: r["blocker"].update(recoveryRoute="continue"),
            "two-markers": lambda r: r.update(contractChangeRequest={"reason": "change"}),
            "empty-contract": lambda r: r.update(blocker=None, contractChangeRequest={}),
            "scalar-contract": lambda r: r.update(blocker=None, contractChangeRequest="change"),
            "scalar-item": lambda r: r.update(itemOutcomes=[None]),
            "unknown-status": lambda r: r["itemOutcomes"][0].update(status="ACCEPTED"),
            "structured-status": lambda r: r["itemOutcomes"][0].update(status=[]),
            "wrong-result-attempt": lambda r: r.update(attempt=2),
            "wrong-packet": lambda r: r.update(taskPacketHash="f" * 64),
            "missing-actor": lambda r: r.pop("actor"),
        }
        for name, mutate in variants.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, revision, result = self.prepare(root)
                mutate(result)
                before = path.read_bytes()
                with self.assertRaises(LifecycleError):
                    self.commit(root, path, revision, result)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse((root / "events.jsonl").exists())

    def test_contract_change_can_preserve_incomplete_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, result = self.prepare(root)
            result.update(blocker=None, contractChangeRequest={"reason": "Missing contract guarantee"})
            self.commit(root, path, revision, result)
            self.assertEqual(json.loads(path.read_text())["tasks"][0]["status"], "VERIFYING")

    def test_rework_archives_incomplete_attempt_and_starts_next_without_run_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, result = self.prepare(root)
            original = json.loads(path.read_text())
            self.commit(root, path, revision, result)
            finding = {"id": "DEADLINE-01", "severity": "HIGH", "status": "open", "title": "Incomplete evidence"}
            review = self.review(result)
            review.update(verdict="REWORK", findings=[finding], summary="Resume only missing proof in next attempt")
            write_json_create(root / "work/WS-01/attempt-1/task-review.json", review)
            apply_task_review_outcome(path, task_id="WS-01", operation_id="rework-incomplete", expected_revision=2,
                                      source_revision=revision, review_path="work/WS-01/attempt-1/task-review.json",
                                      finding_ids=["DEADLINE-01"], reason="Preserve attempt and request rework")
            archived = json.loads(path.read_text())
            task = archived["tasks"][0]
            self.assertEqual(task["status"], "REWORK")
            self.assertEqual(task["attemptHistory"][0]["result"]["sha256"], canonical_digest(result))
            self.assertEqual(task["attemptHistory"][0]["attemptDeadlineAt"],
                             original["tasks"][0]["attemptDeadlineAt"])
            self.assertEqual(task["attemptHistory"][0]["attemptStartedAt"],
                             original["tasks"][0]["attemptStartedAt"])
            self.assertEqual(task["attemptHistory"][0]["usageTotals"], original["tasks"][0]["usageTotals"])
            start_task(path, task_id="WS-01", operation_id="start-next", expected_revision=3,
                       source_revision=revision, reason="Separate remediation attempt")
            new_state = json.loads(path.read_text())
            self.assertEqual(new_state["tasks"][0]["attempt"], 2)
            self.assertEqual(new_state["runDeadlineAt"], original["runDeadlineAt"])
            self.assertEqual(new_state["runStartedAt"], original["runStartedAt"])
            self.assertEqual(new_state["tasks"][0]["usageTotals"], original["tasks"][0]["usageTotals"])
            self.assertEqual(new_state["tasks"][0]["attemptHistory"], task["attemptHistory"])
            self.assertEqual((root / "work/WS-01/attempt-1/task-result.json").read_text(),
                             json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")

    def test_incomplete_results_keep_actual_change_set_freshness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, result = self.prepare(root)
            (root / "src/example.py").write_text("value = 3\n")
            before = path.read_bytes()
            with self.assertRaises(LifecycleError):
                self.commit(root, path, revision, result)
            self.assertEqual(path.read_bytes(), before)

    def test_complete_accepting_result_still_requires_successful_commands(self):
        for commands in [[], [{"status": "FAIL", "exitCode": 1}], [None]]:
            with self.subTest(commands=commands), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path, revision, result = self.prepare(root)
                result["blocker"] = None
                result["itemOutcomes"][0]["status"] = "COMPLETE"
                result["commands"] = deepcopy(commands)
                before = path.read_bytes()
                if not commands:
                    self.commit(root, path, revision, result)
                    self.assertEqual(json.loads(path.read_text())["tasks"][0]["status"], "VERIFYING")
                else:
                    with self.assertRaises(LifecycleError):
                        self.commit(root, path, revision, result)
                    self.assertEqual(path.read_bytes(), before)

    def test_legacy_incomplete_result_remains_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, result = self.prepare(root)
            state = json.loads(path.read_text())
            state["schemaVersion"] = "agent-workflow-state.v3"
            path.write_text(json.dumps(state))
            before = path.read_bytes()
            with self.assertRaises(LifecycleError) as raised:
                self.commit(root, path, revision, result)
            self.assertEqual(raised.exception.code, "task-result-not-acceptable")
            self.assertEqual(path.read_bytes(), before)

    def test_project_effective_native_deadline_with_same_authorization_refusal(self):
        midnight = datetime(2030, 1, 1, tzinfo=UTC)
        grant = "2030-01-01T03:00:00Z"
        attempt = "2030-01-01T08:00:00Z"
        run = "2030-01-02T00:00:00Z"
        earlier_attempt = "2030-01-01T02:00:00Z"
        after_run = datetime(2030, 1, 2, 1, tzinfo=UTC)
        later_grant = "2030-01-02T03:00:00Z"
        cases = (
            ("early-grant", midnight, True, grant, attempt, "authorization", grant, None, False),
            ("early-attempt", midnight, True, grant, earlier_attempt, "attempt", earlier_attempt, None, False),
            (
                "exact-expiry",
                datetime.fromisoformat(grant),
                True,
                grant,
                attempt,
                "authorization",
                grant,
                "authorization-expired",
                False,
            ),
            ("all-expired", after_run, True, grant, attempt, "authorization", grant, "authorization-expired", True),
            ("technical-expiry", after_run, True, later_grant, attempt, "attempt", attempt, None, True),
            ("missing-grant", midnight, False, None, attempt, "attempt", attempt, "authorization-required", False),
            ("legacy-grant", midnight, True, None, None, "run", run, None, False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, _ = self.prepare(root)
            initial = json.loads(path.read_bytes())
            events = root / initial["eventLog"]
            events.write_bytes(b'{"operationId":"existing-fixture-operation"}\n')
            for name, now, granted, expiry, attempt_expiry, source, deadline, refusal, technical_expired in cases:
                with self.subTest(case=name):
                    state = deepcopy(initial)
                    state["runStartedAt"] = "2030-01-01T00:00:00Z"
                    state["runDeadlineAt"] = run
                    state["authorization"] = {"required": not granted, "granted": granted}
                    if expiry is not None:
                        state["authorization"]["expiresAt"] = expiry
                    task = state["tasks"][0]
                    task["attemptStartedAt"] = "2030-01-01T00:00:00Z"
                    if attempt_expiry is None:
                        del task["attemptDeadlineAt"]
                    else:
                        task["attemptDeadlineAt"] = attempt_expiry
                    path.write_text(json.dumps(state))
                    before = path.read_bytes()
                    journal = events.read_bytes()
                    with (
                        patch("agent_lifecycle.workflow.state.datetime", wraps=datetime) as guard_clock,
                        patch("agent_lifecycle.workflow.query.datetime", wraps=datetime) as query_clock,
                    ):
                        guard_clock.now.return_value = now
                        query_clock.now.return_value = now
                        task_deadline = status(path)["taskDeadlines"]["WS-01"]
                        self.assertEqual(status(path, full=True)["taskDeadlines"]["WS-01"], task_deadline)
                        continuation = continue_workflow(
                            state_path=path,
                            manifest_path=root / state["manifestPath"],
                            lock_path=root / "plans/package/.agent-plan/package/plan.lock.json",
                            operation_id="inspect-effective-deadline",
                            expected_revision=1,
                            source_revision=revision,
                            reason="Read-only deadline inspection",
                        )
                        self.assertEqual(continuation["deadline"], task_deadline)
                        self.assertEqual(task_deadline["effectiveDeadlineAt"], deadline)
                        self.assertEqual(task_deadline["effectiveDeadlineSource"], source)
                        self.assertEqual(task_deadline["authorizationRefusalCode"], refusal)
                        self.assertIs(task_deadline["technicalDeadlineExpired"], technical_expired)
                        self.assertEqual(continuation["mode"], "PROJECT")
                        self.assertFalse(continuation["stateWritten"])
                        body = {key: value for key, value in continuation.items() if key != "receiptDigest"}
                        self.assertEqual(continuation["receiptDigest"], canonical_digest(body))
                        if refusal == "authorization-expired":
                            self.assertEqual(continuation["status"], "BLOCKED")
                            self.assertEqual([blocker["code"] for blocker in continuation["blockers"]], [refusal])
                            self.assertIsNone(continuation["action"])
                            self.assertIsNone(continuation["nextAction"])
                            self.assertEqual(continuation["requiredInputs"], [])
                        else:
                            self.assertEqual(continuation["status"], "WAITING")
                            self.assertEqual(continuation["blockers"], [])
                            self.assertEqual(continuation["action"]["route"], "task-result")
                            self.assertEqual(continuation["nextAction"]["type"], "wait-for-active-tasks")
                        if refusal is None:
                            require_current_authorization(state)
                        else:
                            with self.assertRaises(LifecycleError) as rejected:
                                require_current_authorization(state)
                            self.assertEqual(rejected.exception.code, refusal)
                    after = path.read_bytes()
                    journal_after = events.read_bytes()
                    self.assertEqual(after, before)
                    self.assertEqual(journal_after, journal)
                    print("R5406_CASE=" + json.dumps({
                        "case": name,
                        "statusDeadline": task_deadline,
                        "continuationDeadline": continuation["deadline"],
                        "nativeGuard": refusal or "ALLOW",
                        "before": {
                            "state": hashlib.sha256(before).hexdigest(),
                            "events": hashlib.sha256(journal).hexdigest(),
                        },
                        "after": {
                            "state": hashlib.sha256(after).hexdigest(),
                            "events": hashlib.sha256(journal_after).hexdigest(),
                        },
                    }, sort_keys=True))

    def test_source_usage_at_technical_deadline_retains_native_guard_precedence(self):
        expiry = "2030-01-01T03:00:00Z"
        future = "2030-01-01T04:00:00Z"
        cases = (
            ("run", expiry, future, future, "declared-source-invalid"),
            ("attempt", future, expiry, future, "declared-source-invalid"),
            ("authorization", future, expiry, expiry, "authorization-expired"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, revision, _ = self.prepare(root)
            baseline = json.loads(path.read_bytes())
            for source, run, attempt, grant, refusal in cases:
                with self.subTest(source=source):
                    state = deepcopy(baseline)
                    state["runStartedAt"] = "2030-01-01T00:00:00Z"
                    state["runDeadlineAt"] = run
                    state["authorization"]["expiresAt"] = grant
                    state["tasks"][0]["attemptStartedAt"] = "2030-01-01T00:00:00Z"
                    state["tasks"][0]["attemptDeadlineAt"] = attempt
                    path.write_text(json.dumps(state))
                    before = path.read_bytes()
                    manifest = root / state["manifestPath"]
                    now = datetime.fromisoformat(expiry)
                    with (
                        patch("agent_lifecycle.workflow.state.datetime", wraps=datetime) as auth_clock,
                        patch("agent_lifecycle.workflow.query.datetime", wraps=datetime) as query_clock,
                        patch("agent_lifecycle.workflow.source_usage_prepare.datetime", wraps=datetime) as source_clock,
                    ):
                        for clock in (auth_clock, query_clock, source_clock):
                            clock.now.return_value = now
                        diagnostic = status(path)["taskDeadlines"]["WS-01"]
                        self.assertEqual(diagnostic["effectiveDeadlineAt"], expiry)
                        self.assertEqual(diagnostic["effectiveDeadlineSource"], source)
                        self.assertTrue(diagnostic["technicalDeadlineExpired"])
                        with self.assertRaises(LifecycleError) as rejected:
                            prepare_source_receipt(
                                state_path=path,
                                manifest_path=manifest,
                                lock_path=manifest.with_name("plan.lock.json"),
                                task_id="WS-01",
                                operation_id="inspect-at-expiry",
                                expected_revision=1,
                                source_revision=revision,
                                actor_id="worker",
                                window="work/unused-window.json",
                                out="work/unused-evidence.json",
                            )
                        self.assertEqual(rejected.exception.code, refusal)
                        if refusal == "declared-source-invalid":
                            self.assertIn("original admission window expired", str(rejected.exception))
                    self.assertEqual(path.read_bytes(), before)
                    self.assertFalse((root / state["eventLog"]).exists())
                    self.assertFalse((root / "work/unused-evidence.json").exists())
