"""Signed retained-result registration through real starts in a fixture repository."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.adapter_sessions.stage_launch import verify_stage_sink
from agent_lifecycle.cli.main import main
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, read_json_object
from agent_lifecycle.contracts.operator_signature_schemas import operator_authority_marker
from agent_lifecycle.contracts.workflow_authorization_schemas import (
    WORKFLOW_RETAINED_RESULT_AUTHORIZATION,
    authorization_renewal_bindings,
)
from agent_lifecycle.freeze.package_integrity import build_plan_lock_v2
from agent_lifecycle.workflow import (
    accept_task,
    authorize_execution,
    commit_task_result,
    renew_execution_authorization,
    start_execution,
    start_task,
)
from agent_lifecycle.workflow.artifacts import artifact_identity
from agent_lifecycle.workflow.state import load_state
from agent_lifecycle.workflow.task_transitions import _prepare_task_result, register_retained_result
from tests.contracts.test_operator_signature import envelope, negative_case, policy
from tests.workflow.helpers import (
    _fresh_result,
    _initialize_managed_git_state,
    _model_route,
    _model_usage_receipt,
)
from tests.workflow.test_authorization import _receipt
from tests.workflow.test_authorization_renewal import build_fixture, renew, renewal, seal
from tests.workflow.test_git_meta_pins import _git, _ready_state
from tests.workflow.test_operator_signature_gates import write

TASK = "WS-01"
RESULT = "work/WS-01/attempt-1/task-result.json"
PRIOR = "work/authorization.json"
RECEIPT = "work/registration.json"
SIGNATURE = RECEIPT + ".operator-signature.json"
USAGE = "work/model-usage.json"
REASON = "Register the retained fixture result"
START = datetime(2026, 8, 1, tzinfo=UTC)
EXPIRED = START + timedelta(minutes=2)
GRANT_END = EXPIRED + timedelta(minutes=1)
OPERATOR_CLOCK = "agent_lifecycle.workflow.authorization.operator_observed_at"


def stamp(instant):
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


class FixtureClock(datetime):
    instant = START

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz or UTC)


def execution_grant(state, **changes):
    return seal(
        {
            **_receipt(state),
            "authorizationId": "execution-grant",
            "authorizedBy": "fixture-owner",
            "issuedAt": stamp(START - timedelta(minutes=1)),
            "expiresAt": stamp(START + timedelta(minutes=1)),
            **changes,
        }
    )


def operation(path, operation_id, **changes):
    state = load_state(path)
    return {
        "operation_id": operation_id,
        "expected_revision": state["stateRevision"],
        "source_revision": state["sourceRevision"],
        "reason": REASON,
        **changes,
    }


def protected_bytes(path):
    root = path.parent
    files = [path, root / "events.jsonl", *root.glob("*.storage/**/*")]
    files += list((root / "work").rglob("*"))
    return {entry: entry.read_bytes() for entry in files if entry.is_file()}


class RetainedResultRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, FixtureClock, "instant", START)
        for module in (
            "contracts.workflow_authorization_schemas",
            "workflow.state",
            "workflow.task_transitions",
            "workflow.query",
        ):
            self.enterContext(patch(f"agent_lifecycle.{module}.datetime", FixtureClock))
        self.enterContext(patch(OPERATOR_CLOCK, lambda: stamp(FixtureClock.instant)))

    def start_fixture(self, root, *, mode="required", evidence=False, prior_plan=False, drift=None, worker=None):
        FixtureClock.instant = START
        path = _ready_state(root)
        state = load_state(path)
        if prior_plan:
            state.update(planRevision=2, stateRevision=3)
            write(path, state)
        _initialize_managed_git_state(root, path)
        state = read_json_object(path)
        state.update(
            phase="AWAITING_AUTHORIZATION",
            authorization={"required": True, "granted": False},
            runStartedAt=stamp(START),
            runDeadlineAt=stamp(START + timedelta(hours=2)),
            writePolicy={"readOnly": ["protected"], "forbiddenWrites": [], "leadOwned": []},
        )
        task = state["tasks"][0]
        sibling = deepcopy(task)
        sibling.update(id="WS-02", status="ACCEPTED", writes=["accepted"])
        state["tasks"].append(sibling)
        if mode != "required":
            state["schemaVersion"] = "agent-workflow-state.v4"
            state.pop("storage")
            state.pop("operatorSignatureAuthority")
            if mode == "advisory":
                state["operatorSignaturePolicy"] = policy("advisory")
            else:
                state.pop("operatorSignaturePolicy")
        if evidence:
            task["modelRoute"] = _model_route()
        plan = root / state["manifestPath"]
        manifest = read_json_object(plan)
        manifest["baseRevision"] = {
            "sha": "different" if drift == "base" else state["sourceRevision"],
            "ref": "fixture",
        }
        if mode == "required" and worker is None:
            # Declare the operator inputs before freezing. The worker has no grant on work/.
            inputs = [
                PRIOR,
                PRIOR + ".operator-signature.json",
                plan.with_name("operator-freeze-signature.json").relative_to(root).as_posix(),
            ]
            if prior_plan:
                inputs.append("work/earlier-plan-grant.json")
            state["writePolicy"]["leadOwned"] = [{"path": name, "reason": "operator input"} for name in inputs]
            manifest.update(state["writePolicy"])
        if worker is not None:
            manifest.update(state["writePolicy"])
            manifest["workstreams"].append({key: sibling[key] for key in ("id", "owner", "writes", "dependsOn")})
            state["packetSet"]["packetSetHash"] = canonical_digest(
                {"packets": {t["id"]: t["packet"]["sha256"] for t in state["tasks"]}}
            )
            _git(root, "worktree", "add", "-q", "--detach", str(worker), state["sourceRevision"])
        if drift == "package":
            manifest["package"]["id"] = "different"
        for field in ("operatorSignaturePolicy", "operatorSignatureAuthority"):
            if field in state:
                manifest[field] = state[field]
        if mode == "required":
            manifest.update(
                planFiles=[state["manifestPath"]],
                packageIntegrity={
                    "required": True,
                    "lockSchemaVersion": "agent-plan-lock.v2",
                    "allowedUnlistedFiles": ["plan.lock.json", "operator-freeze-signature.json"],
                },
            )
            write(plan.with_name("operator-freeze-signature.json"), envelope(manifest))
        write(plan, manifest)
        state["planDigest"] = state["packetSet"]["manifestDigest"] = canonical_digest(manifest)
        lock_path = plan.with_name("plan.lock.json")
        lock = (
            build_plan_lock_v2(manifest, repository_root=root)
            if mode == "required"
            else {
                **read_json_object(lock_path),
                "manifestHash": state["planDigest"],
            }
        )
        write(lock_path, lock)
        state["packetSet"]["planLockSha256"] = hashlib.sha256(lock_path.read_bytes()).hexdigest()
        if prior_plan:
            old_path = "work/earlier-plan-grant.json"
            old = execution_grant(
                state, stateRevision=1, planRevision=1, planDigest="9" * 64, authorizationId="earlier-plan-id"
            )
            write(root / old_path, old)
            # Preserve a consistent journal at launch. The registration test then
            # exercises the original legacy receipt-reference representation.
            state["operationLedger"]["earlier-authorize"] = {
                "stateRevision": 2,
                "eventType": "execution-authorized",
                "recordedAt": stamp(START - timedelta(minutes=2)),
            }
            write(
                root / "events.jsonl",
                {
                    "runId": state["runId"],
                    "packageId": state["packageId"],
                    "schemaVersion": "agent-workflow-event.v1",
                    "operationId": "earlier-authorize",
                    **state["operationLedger"]["earlier-authorize"],
                    "payload": {"authorizationReceipt": artifact_identity(root, old_path, old)},
                },
            )
        write(path, state)
        prior = execution_grant(state)
        write(root / PRIOR, prior)
        if mode == "required":
            write(
                root / (PRIOR + ".operator-signature.json"),
                envelope(state, "authorize", operation_id="authorize", subject=prior),
            )
        authorize_execution(path, receipt_path=PRIOR, **operation(path, "authorize"))
        start_execution(path, **operation(path, "run-start"))
        start_task(path, task_id=TASK, source_worktree=worker, **operation(path, "task-start"))
        product = worker or root
        (product / "src/example.py").write_text("value = 2\n", encoding="utf-8")
        write(root / RESULT, _fresh_result(product, path, attempt=1))
        FixtureClock.instant = EXPIRED
        return path

    def grant(self, path, *, sign=True, **changes):
        root, state = path.parent, load_state(path)
        result = read_json_object(root / RESULT)
        change_set = canonical_digest(result["changeSet"])
        evidence = {
            "changeSetDigest": change_set,
            "controllerGateReceipts": [],
            "modelUsageReceipt": None,
            "budgetTargets": None,
            "lifecycleControlPostActionDigest": None,
        }
        if state["tasks"][0].get("modelRoute"):
            model = _model_usage_receipt(_model_route())
            model.update(sourceRevision=state["sourceRevision"], planDigest=state["planDigest"])
            write(root / USAGE, model)
            evidence["modelUsageReceipt"] = artifact_identity(root, USAGE, model)

        receipt = seal(
            {
                **authorization_renewal_bindings(state),
                "schemaVersion": WORKFLOW_RETAINED_RESULT_AUTHORIZATION,
                "purpose": "REGISTER_RETAINED_RESULT",
                "status": "PASS",
                "decision": "ALLOW",
                "authorizationId": "registration-grant",
                "authorizedBy": policy()["trustRoot"]["keys"][0]["fingerprint"],
                "issuedAt": stamp(EXPIRED),
                "expiresAt": stamp(GRANT_END),
                "previousAuthorizationId": "execution-grant",
                "registrationStateDigest": canonical_digest(state),
                "operationId": "register",
                "targetStateRevision": state["stateRevision"] + 1,
                "taskId": TASK,
                "attempt": 1,
                "result": artifact_identity(root, RESULT, result),
                "changeSetDigest": change_set,
                "evidenceDigest": canonical_digest(evidence),
                "reason": REASON,
                **changes,
            }
        )
        write(root / RECEIPT, receipt)
        if sign:
            write(root / SIGNATURE, envelope(state, "authorize", operation_id=receipt["operationId"], subject=receipt))
        return receipt

    def register(self, path, *, evidence=False, operation_id="register", **changes):
        return register_retained_result(
            path,
            task_id=TASK,
            result_path=RESULT,
            registration_receipt_path=RECEIPT,
            **operation(path, operation_id, **changes),
            **({"model_usage_receipt_path": USAGE} if evidence else {}),
        )

    def assert_refused(self, path, code, call=None):
        before = protected_bytes(path)
        with self.assertRaises(LifecycleError) as caught:
            (call or partial(self.register, path))()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(protected_bytes(path), before)

    def test_expired_baseline_and_signed_cli_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.start_fixture(root, evidence=True)
            state = load_state(path)
            journal = root / "events.jsonl"
            self.assert_refused(
                path,
                "authorization-expired",
                lambda: commit_task_result(
                    path,
                    task_id=TASK,
                    result_path=RESULT,
                    **operation(path, "ordinary"),
                ),
            )
            grant = self.grant(path)
            before = protected_bytes(path)
            args = {
                "state": path,
                "task": TASK,
                "operation-id": "register",
                "expected-revision": state["stateRevision"],
                "source-revision": state["sourceRevision"],
                "reason": REASON,
                "result": RESULT,
                "registration-receipt": RECEIPT,
                "model-usage-receipt": USAGE,
            }
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(
                    [
                        "workflow",
                        "task-result-register",
                        *(part for key, value in args.items() for part in ("--" + key, str(value))),
                    ]
                )
            self.assertEqual(code, 0, stdout.getvalue())
            output, current = json.loads(stdout.getvalue()), load_state(path)
            self.assertEqual(output["phase"], "RUNNING")
            self.assertEqual(output["tasks"][0]["status"], "VERIFYING")
            self.assertEqual(output["deadline"]["authorizationRefusalCode"], "authorization-expired")
            self.assertEqual(current["stateRevision"], grant["targetStateRevision"])
            self.assertEqual(current["tasks"][1:], state["tasks"][1:])
            for key in ("authorization", "runStartedAt", "runDeadlineAt", "budgets", "phase"):
                self.assertEqual(current[key], state[key])
            task = current["tasks"][0]
            for key in ("attempt", "attemptStartedAt", "attemptDeadlineAt", "gitMetaPins", "attemptHistory"):
                self.assertEqual(task[key], state["tasks"][0][key])
            self.assertEqual(task["result"], grant["result"])
            self.assertEqual(
                {p: p.read_bytes() for p in before if p not in {path, journal}},
                {p: raw for p, raw in before.items() if p not in {path, journal}},
            )
            events = journal.read_bytes()
            self.assertTrue(events.startswith(before[journal]))
            self.assertEqual(len(events.splitlines()), 4)
            event = json.loads(events.splitlines()[-1])
            self.assertEqual(event["eventType"], "task-result-committed")
            registration = event["payload"]["retainedResultRegistration"]
            self.assertTrue(registration["operatorSignature"]["signatureVerified"])
            self.assertEqual(canonical_digest(registration["evidence"]), grant["evidenceDigest"])
            self.assert_refused(
                path,
                "authorization-expired",
                lambda: start_task(
                    path,
                    task_id="WS-02",
                    **operation(path, "start-sibling"),
                ),
            )
            self.assert_refused(
                path,
                "authorization-expired",
                lambda: verify_stage_sink(
                    None,
                    {"pins": {}, "statePath": str(path)},
                ),
            )
            self.assert_refused(
                path,
                "authorization-expired",
                lambda: accept_task(
                    path,
                    task_id=TASK,
                    review_path="work/review.json",
                    operation_id="accept",
                    expected_revision=current["stateRevision"],
                    reason=REASON,
                ),
            )
            self.assert_refused(path, "duplicate-operation")
            renewal_path = "work/renewal.json"
            write(
                root / renewal_path,
                seal(
                    {
                        **renewal(current),
                        "authorizedBy": "fixture-owner",
                        "authorizationId": grant["authorizationId"],
                        "issuedAt": stamp(EXPIRED),
                    }
                ),
            )
            apply_renewal = partial(
                renew_execution_authorization, path, receipt_path=renewal_path, **operation(path, "renew")
            )
            self.assert_refused(path, "authorization-receipt-replayed", apply_renewal)
            registration["authorizationId"] = "different"
            journal.write_bytes(before[journal] + canonical_bytes(event) + b"\n")
            self.assert_refused(path, "invalid-workflow-event-log", apply_renewal)

    def test_deadlines_and_signature_expire_before_commit(self):
        for name in (
            "runDeadlineAt",
            "attemptDeadlineAt",
            "runStartedAt",
            "attemptStartedAt",
            "extended",
            "shifted",
            "grant",
            "in-flight",
            "signature",
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = self.start_fixture(Path(tmp))
                state, grant = load_state(path), self.grant(path)
                if name in {"in-flight", "signature"}:
                    final = GRANT_END if name == "in-flight" else EXPIRED + timedelta(seconds=1)
                    if name == "signature":
                        write(
                            path.parent / SIGNATURE,
                            envelope(
                                state, "authorize", operation_id="register", subject=grant, expiresAt=stamp(final)
                            ),
                        )
                    code = "operator-signature-invalid" if name == "signature" else "authorization-expired"
                    with patch(OPERATOR_CLOCK, side_effect=[stamp(EXPIRED), stamp(final)]):
                        self.assert_refused(path, code)
                elif name == "grant":
                    FixtureClock.instant = GRANT_END
                    self.assert_refused(path, "authorization-expired")
                else:
                    subject = state if name.startswith("run") else state["tasks"][0]
                    code = "retained-result-deadline-unavailable"
                    if name.endswith("StartedAt"):
                        subject.pop(name)
                    elif name == "extended":
                        state["budgets"]["maxTaskWallSeconds"] = 7200
                        subject["attemptDeadlineAt"] = stamp(START + timedelta(hours=2))
                    elif name == "shifted":
                        subject["attemptStartedAt"] = stamp(START + timedelta(seconds=1))
                    else:
                        subject[name] = stamp(EXPIRED)
                        code = "retained-result-deadline-expired"
                    write(path, state)
                    self.assert_refused(path, code)

    def test_wrong_binding_and_signature_refuse(self):
        cases = {
            "stale": "state-revision-mismatch",
            "next-revision": "authorization-lineage-mismatch",
            "wrong-task": "authorization-lineage-mismatch",
            "wrong-actor": "operator-signature-invalid",
            "missing": "operator-signature-missing",
            "off": "operator-signature-required",
            "bad-advisory": "operator-signature-required",
        }
        for case, code in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                mode = {"off": "off", "bad-advisory": "advisory"}.get(case, "required")
                path = self.start_fixture(Path(tmp), mode=mode)
                state = load_state(path)
                changes = {
                    "next-revision": {"targetStateRevision": state["stateRevision"] + 2},
                    "wrong-task": {"taskId": "WS-02"},
                    "wrong-actor": {"authorizedBy": "unverified-person"},
                }
                grant = self.grant(path, sign=case not in {"missing", "off"}, **changes.get(case, {}))
                if case == "bad-advisory":
                    _, signature = negative_case(state, "authorize", "unpinned", operation_id="register", subject=grant)
                    write(path.parent / SIGNATURE, signature)
                args = {"expected_revision": state["stateRevision"] - 1} if case == "stale" else {}
                self.assert_refused(path, code, partial(self.register, path, **args))

    def test_changed_evidence_refuses_without_writes(self):
        cases = {
            "result": "authorization-lineage-mismatch",
            "usage": "authorization-lineage-mismatch",
            "pin": "git-meta-pins-changed",
            "protected": "task-ownership-violation",
            "a5": "plan-lock-mismatch",
            "policy": "operator-signature-invalid",
            "lock": "plan-lock-mismatch",
            "base": "plan-lock-mismatch",
            "package": "plan-lock-mismatch",
        }
        for change, code in cases.items():
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = self.start_fixture(root, evidence=True, drift=change)
                state = load_state(path)
                if change == "protected":
                    state["tasks"][0]["readOnly"] = state.pop("writePolicy")["readOnly"]
                    write(path, state)
                if change == "policy":
                    trust = state["operatorSignaturePolicy"]
                    trust["trustRoot"]["rootId"] = "different-root"
                    state["operatorSignatureAuthority"] = operator_authority_marker(trust)
                    write(path, state)
                self.grant(path)
                plan = root / state["manifestPath"]
                json_paths = {"result": root / RESULT, "usage": root / USAGE, "a5": plan}
                if change in json_paths:
                    artifact = json_paths[change]
                    write(artifact, {**read_json_object(artifact), "diagnostic": "changed"})
                elif change not in {"policy", "base", "package"}:
                    artifact = {
                        "lock": plan.with_name("plan.lock.json"),
                        "pin": root / ".git/config",
                        "protected": root / "protected",
                    }[change]
                    prior = artifact.read_bytes() if artifact.exists() else b""
                    artifact.write_bytes(prior + b"\n")
                self.assert_refused(path, code, partial(self.register, path, evidence=True))

    def test_predecessor_and_historical_grant_ids(self):
        for change in (
            "revoked",
            "ledger",
            "unsigned",
            "prior-id",
            "history-id",
            "malformed",
            "start",
            "op",
            "repeat",
            "future",
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = self.start_fixture(
                    root, prior_plan=change in {"prior-id", "history-id", "malformed", "op", "repeat"}
                )
                state = load_state(path)
                journal = root / "events.jsonl"
                events = [json.loads(line) for line in journal.read_bytes().splitlines()]
                if events[0]["operationId"] == "earlier-authorize":
                    state["operationLedger"].pop("earlier-authorize")
                    events[0].pop("schemaVersion")
                    events[0].pop("recordedAt")
                code = "invalid-retained-result-authorization"
                if change == "revoked":
                    state["authorization"]["revoked"] = True
                elif change == "ledger":
                    state["operationLedger"].pop("authorize")
                elif change == "unsigned":
                    events[0]["payload"].pop("operatorSignature")
                    state["authorization"].pop("operatorSignature")
                elif change == "prior-id":
                    code = "authorization-receipt-replayed"
                elif change == "history-id":
                    events[0]["payload"]["authorizationId"] = "different"
                    code = "invalid-workflow-event-log"
                elif change == "start":
                    events.pop()
                    code = "a5-context-invalid"
                elif change == "op":
                    code = "duplicate-operation"
                elif change in {"repeat", "future"}:
                    code = "retained-result-deadline-unavailable"
                    if change == "repeat":
                        events.insert(
                            1,
                            {
                                **events[-2],
                                "stateRevision": 3,
                                "operationId": "earlier-start",
                                "recordedAt": stamp(START - timedelta(seconds=1)),
                            },
                        )
                    else:
                        events[-1]["recordedAt"] = stamp(GRANT_END)
                else:
                    events[0].update(eventType="task-result-committed", payload={"retainedResultRegistration": {}})
                    code = "invalid-workflow-event-log"
                write(path, state)
                journal.write_bytes(b"".join(canonical_bytes(event) + b"\n" for event in events))
                op = "earlier-authorize" if change == "op" else "register"
                self.grant(
                    path, operationId=op, **({"authorizationId": "earlier-plan-id"} if change == "prior-id" else {})
                )
                self.assert_refused(path, code, partial(self.register, path, operation_id=op))

    def test_renewal_predecessor_must_match_previous_execution_grant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, _, _ = build_fixture(root)
            for number in (1, 2, 3):
                name = f"work/renewal-{number}.json"
                write(root / name, renewal(load_state(path), number=number))
                if number < 3:
                    renew(path, receipt=name, operation=f"renew-{number}")
            journal = root / "events.jsonl"
            lines = journal.read_bytes().splitlines(keepends=True)
            event = json.loads(lines[-1])
            call = partial(renew, path, receipt=name, operation="renew-3")
            for wrong_id in ("fixture-old", []):
                event["payload"]["previousAuthorizationId"] = wrong_id
                journal.write_bytes(b"".join(lines[:-1]) + canonical_bytes(event) + b"\n")
                self.assert_refused(path, "invalid-workflow-event-log", call)

    def test_rechecks_canonical_state_and_evidence_after_signature(self):
        for state_change in (False, True):
            with self.subTest(state_change=state_change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = self.start_fixture(root)
                state = load_state(path)
                state["fixtureNumber"] = 1
                write(path, state)
                self.grant(path)
                target = path if state_change else root / RESULT
                changed = {"fixtureNumber": 1.0} if state_change else {"summary": "changed during preparation"}
                code = "state-revision-mismatch" if state_change else "archived-artifact-changed"
                original = protected_bytes(path)

                with (
                    patch("agent_lifecycle.workflow.task_transitions._prepare_task_result") as hook,
                    self.assertRaises(LifecycleError) as caught,
                ):

                    def mutate(*args, hook=hook, target=target, changed=changed, **kwargs):
                        prepared = _prepare_task_result(*args, **kwargs)
                        if hook.call_count == 2:
                            write(target, {**read_json_object(target), **changed})
                        return prepared

                    hook.side_effect = mutate
                    self.register(path)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(protected_bytes(path), {**original, target: target.read_bytes()})

    def test_concurrent_duplicate_commits_once(self):
        for linked in (False, True):
            with self.subTest(linked=linked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                worker = root / "worker" if linked else None
                path = self.start_fixture(root / "controller", worker=worker)
                before = load_state(path)
                grant = self.grant(path)

                def submit(_, path=path, grant=grant):
                    try:
                        self.register(path, expected_revision=grant["stateRevision"])
                    except LifecycleError as exc:
                        return exc.code
                    return "committed"

                with ThreadPoolExecutor(max_workers=2) as pool:
                    self.assertCountEqual(pool.map(submit, range(2)), ["committed", "state-revision-mismatch"])
                self.assertEqual(load_state(path)["stateRevision"], grant["targetStateRevision"])
                current = load_state(path)
                task = current["tasks"][0]
                self.assertEqual(task["status"], "VERIFYING")
                self.assertEqual(task["result"], grant["result"])
                self.assertEqual(current["authorization"], before["authorization"])
                entries = (path.parent / "events.jsonl").read_bytes().splitlines()
                self.assertEqual(sum(json.loads(line)["eventType"] == "task-result-committed" for line in entries), 1)
                if worker:
                    self.assertEqual(task["sourceWorktreeBinding"], before["tasks"][0]["sourceWorktreeBinding"])
                    self.assertNotEqual(
                        (worker / "src/example.py").read_bytes(), (path.parent / "src/example.py").read_bytes()
                    )
