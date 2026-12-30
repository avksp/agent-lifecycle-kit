"""A recorded negative review must pause work without authorizing another attempt."""

import contextlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.compiler.task_packets import compile_task_packets
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3
from agent_lifecycle.freeze import build_plan_lock_v2
from agent_lifecycle.workflow import adopt_plan, plan_ownership
from agent_lifecycle.workflow.adoption_paths import registered_outputs
from agent_lifecycle.workflow.state import load_state
from agent_lifecycle.workflow.task_transitions import _require_no_active_sibling, _rework_disposition
from tests.cli.helpers import _run_cli
from tests.workflow import helpers, test_task_execution
from tests.workflow.test_plan_ownership import _audit_inputs


def _replacement(root, manifest, *, upgrade_revision=None):
    old = root / "plans/package"
    new = root / "plans/successor"
    shutil.copytree(old / ".agent-plan", new / ".agent-plan")
    target = new / manifest.relative_to(old)
    data = json.loads(target.read_text(encoding="utf-8").replace("plans/package", "plans/successor"))
    data["planRevision"] += 1
    for item in data["acceptance"]["evidence"]:
        item["artifactPath"] = item["artifactPath"].replace("work/", "work/revised/")
    paths = data["workstreams"][0]["artifactPaths"]
    for key, value in paths.items():
        paths[key] = value.replace("work/", "work/revised/")
    if upgrade_revision:
        from agent_lifecycle.contracts.operator_signature_schemas import operator_authority_marker
        from tests.contracts.test_operator_signature import policy

        data["baseRevision"] = {"sha": upgrade_revision, "ref": "HEAD"}
        data["operatorSignaturePolicy"] = policy()
        data["operatorSignatureAuthority"] = operator_authority_marker(data["operatorSignaturePolicy"])
        data["packageIntegrity"]["allowedUnlistedFiles"].append("operator-freeze-signature.json")
    if data.get("operatorSignaturePolicy"):
        data["leadOwned"] = [
            {"path": path, "reason": "operator input"}
            for path in ("grant2.json", "grant2.json.operator-signature.json")
        ]
        from tests.contracts.test_operator_signature import envelope

        (target.parent / "operator-freeze-signature.json").write_bytes(canonical_bytes(envelope(data)) + b"\n")
    target.write_bytes(canonical_bytes(data) + b"\n")
    lock = build_plan_lock_v2(data, repository_root=root)
    (target.parent / "plan.lock.json").write_bytes(canonical_bytes(lock) + b"\n")
    compile_task_packets(target, repository_root=root, write=True)
    return target


class RecordedReworkTests(unittest.TestCase):
    def test_signed_replacement_keeps_previous_controller_files(self):
        self._signed_replacement(upgrade=False)

    def test_upgrade_retains_previous_advisory_plan(self):
        self._signed_replacement(upgrade=True)

    def _signed_replacement(self, *, upgrade):
        from agent_lifecycle.contracts import write_json_create
        from agent_lifecycle.workflow import authorize_execution, start_execution
        from tests.contracts.test_operator_signature import envelope
        from tests.workflow.test_authorization import _receipt
        from tests.workflow.test_plan_ownership import _prepare

        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()

            def replace(path):
                previous = load_state(path)

                def opts(op):
                    return dict(
                        operation_id=op,
                        expected_revision=load_state(path)["stateRevision"],
                        source_revision=previous["sourceRevision"],
                    )

                adopt_plan(
                    path,
                    manifest_path=_replacement(
                        root,
                        root / previous["manifestPath"],
                        upgrade_revision=previous["sourceRevision"] if upgrade else None,
                    ),
                    reset_tasks=False,
                    start_mode="approval-required",
                    **opts("adopt-next"),
                )
                current = load_state(path)
                grant = _receipt(current)
                grant["authorizationId"] = "auth-2"
                del grant["receiptDigest"]
                grant["receiptDigest"] = canonical_digest(grant)
                write_json_create(root / "grant2.json", grant)
                write_json_create(
                    root / "grant2.json.operator-signature.json",
                    envelope(current, "authorize", operation_id="grant-next", subject=grant),
                )
                authorize_execution(path, receipt_path="grant2.json", reason="fixture", **opts("grant-next"))
                start_execution(path, reason="fixture", **opts("run-next"))
                command = ["workflow", "task-preflight", "--state", str(path), "--task", "WS-01"]
                rc, result = _run_cli(command)
                self.assertEqual(rc, 0, result)
                if upgrade:
                    return
                before = path.read_bytes(), (root / "events.jsonl").read_bytes()
                signature = (root / previous["manifestPath"]).with_name("operator-freeze-signature.json")
                for artifact in (root / "grant.json", root / "grant.json.operator-signature.json", signature):
                    with self.subTest(artifact=artifact):
                        saved = artifact.read_bytes()
                        try:
                            artifact.write_bytes(saved + b" ")
                            rc, result = _run_cli(command)
                            self.assertEqual(rc, 2, result)
                            self.assertEqual(before, (path.read_bytes(), (root / "events.jsonl").read_bytes()))
                        finally:
                            artifact.write_bytes(saved)

            _, _, _, _, task, _, _ = _prepare(
                root, False, signed=not upgrade, advisory=upgrade, typed=True, before_start=replace
            )
            self.assertEqual(task["status"], "RUNNING")

    def test_replacement_before_first_result(self):
        from agent_lifecycle.workflow import start_execution
        from tests.workflow.test_plan_ownership import _prepare

        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()

            def replace(path):
                previous = load_state(path)
                self.assertEqual([t["attempt"] for t in previous["tasks"]], [0, 0])
                replacement = _replacement(root, root / previous["manifestPath"])
                adopt_plan(
                    path,
                    manifest_path=replacement,
                    operation_id="adopt-next",
                    expected_revision=previous["stateRevision"],
                    source_revision=previous["sourceRevision"],
                    reset_tasks=False,
                    start_mode="auto-after-freeze",
                    authorized_by="fixture",
                )
                state = load_state(path)
                task = state["tasks"][0]
                _, frozen = plan_ownership._verified_inventory(root, previous, previous["packetSet"])
                packets = {previous["packetSet"]["path"]} | {t["packet"]["path"] for t in previous["tasks"]}
                self.assertEqual(len(packets), 3)
                for observed in (frozen, packets, {previous["tasks"][1]["packet"]["path"]}):
                    with self.subTest(observed=observed):
                        self.assertEqual(
                            plan_ownership.verified_prior_paths(root, state, task, observed | {"other.json"}), observed
                        )
                with patch.dict(state["priorSnapshots"][-1], sourceRevision="a" * 40):
                    self.assertFalse(plan_ownership.verified_prior_paths(root, state, task, packets | frozen))
                for name in packets:
                    with self.subTest(changed=name):
                        artifact = root / name
                        saved = artifact.read_bytes()
                        try:
                            artifact.write_bytes(saved + b" ")
                            with self.assertRaises(LifecycleError):
                                plan_ownership.verified_prior_paths(root, state, task, {name})
                        finally:
                            artifact.write_bytes(saved)
                start_execution(
                    path,
                    operation_id="run-next",
                    expected_revision=state["stateRevision"],
                    source_revision=state["sourceRevision"],
                    reason="fixture",
                )

            _, _, _, _, task, _, _ = _prepare(
                root, False, visible_state=4, typed=True, dependent=True, before_start=replace
            )
            self.assertEqual(task["status"], "RUNNING")

    def test_verified_reports_survive_reopen_and_replacement(self):
        for version in (4, 5):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                self._record_and_replace(Path.cwd(), version)

    def test_audit_only_rework_is_retained_without_starting_an_attempt(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            self._record_and_replace(Path.cwd(), 4, audit_only=True)

    def _record_and_replace(
        self, root, version, *, audit_only=False, blocked=False, approval=False, dependent=False, expanded_rework=False
    ):
        state, manifest, command, opts, name, audit, revision = _audit_inputs(
            self,
            root,
            False,
            typed=True,
            visible_state=version,
            approval=approval,
            dependent=dependent,
            expanded_rework=expanded_rework,
        )
        original = load_state(state)
        path = root / name
        journal = root / "events.jsonl"
        request = [
            "workflow",
            "task-review-apply",
            *opts,
            "--review",
            name,
            "--record-rework-only",
            "--expected-revision",
            str(original["stateRevision"]),
            "--operation-id",
            "record",
            "--source-revision",
            revision,
            "--reason",
            "plan decision needed",
        ]

        def refuse(args, expected=None):
            before = state.read_bytes(), journal.read_bytes()
            rc, response = _run_cli(args)
            self.assertNotEqual(rc, 0, response)
            if expected:
                self.assertEqual(response["code"], expected)
            self.assertEqual((state.read_bytes(), journal.read_bytes()), before)

        refuse(request, "task-rework-verdict-required")
        review_ids = ["F1", "F2", "F3"] if expanded_rework else ["F1"]
        if audit_only:
            # Submit a complete review but omit a required receipt from the audit.
            index = command.index("--evidence")
            (root / command[index + 1]).unlink()
            del command[index : index + 2]
        else:
            review = json.loads(path.read_bytes())
            review.update(
                verdict="REWORK",
                findings=[{"id": key, "status": "open", "severity": "HIGH", "message": "fix"} for key in review_ids],
            )
            if expanded_rework:
                for i, check in enumerate(review["acceptanceChecks"]):
                    check.update(status="FAIL", findingIds=[review_ids[i % len(review_ids)]])
            path.write_bytes(canonical_bytes(review) + b"\n")
        rc, info = _run_cli(command)
        self.assertEqual(rc, 0, info)
        self.assertEqual(info["verdict"], "REWORK")
        audit_path = root / audit
        report = json.loads(audit_path.read_bytes())
        if version == 5 or blocked:
            # A blocked audit may have additional open findings even when
            # it does not itself request remediation.
            report["verdict"] = "BLOCKED"
            report.pop("reportDigest")
            report["reportDigest"] = canonical_digest(report)
            audit_path.write_bytes(canonical_bytes(report) + b"\n")
        audit_ids = {f["id"] for f in report["findings"] if f["status"] == "open"}
        ids = sorted(audit_ids if audit_only else audit_ids.union(review_ids))
        self.assertGreater(len(ids), 0 if audit_only else 1)
        with patch("agent_lifecycle.workflow.task_transitions.task_implementation_audit_required", return_value=True):
            refuse(request, "task-rework-verdict-required" if audit_only else "implementation-audit-required")
        request += ["--implementation-audit", audit]
        refuse([*request, "--finding-id", "F1"], "task-rework-finding-mismatch")
        rc, payload = _run_cli(request)
        self.assertEqual(rc, 0, payload)
        held = load_state(state)
        self.assertEqual(held["phase"], "BLOCKED")
        self.assertEqual(held["stateRevision"], original["stateRevision"] + 1)
        self.assertEqual(held["authorization"], original["authorization"])
        blocker = held["blocker"]
        self.assertEqual(blocker["findingIds"], ids)
        self.assertEqual(blocker["implementationAuditReport"]["verdict"], report["verdict"])
        self.assertEqual(blocker["cause"], "task-remediation-disabled")
        self.assertEqual(held["tasks"][0], {**original["tasks"][0], "blocker": blocker})
        self.assertTrue({name, audit} <= registered_outputs(held, root))
        rc, step = _run_cli(["workflow", "next", "--state", str(state)])
        self.assertEqual((rc, step["type"]), (0, "adopt-plan"))
        self.assertEqual(step["blocker"], blocker)
        refuse(request)
        refuse(
            [
                "workflow",
                "resolve",
                "--state",
                str(state),
                "--operation-id",
                "resume",
                "--expected-revision",
                str(held["stateRevision"]),
                "--reason",
                "resume",
            ],
            "typed-blocker-route-required",
        )
        replacement = _replacement(root, manifest)

        def adopt():
            adopt_plan(
                state,
                manifest_path=replacement,
                operation_id="adopt-next",
                expected_revision=held["stateRevision"],
                source_revision=revision,
                reset_tasks=True,
                start_mode="approval-required",
                authorized_by=None,
            )

        for artifact in (path, audit_path):
            original_bytes = artifact.read_bytes()
            before = state.read_bytes(), journal.read_bytes()
            artifact.write_bytes(original_bytes + b" ")
            with self.assertRaises(LifecycleError) as raised:
                adopt()
            self.assertEqual(raised.exception.code, "archived-artifact-changed")
            self.assertEqual((state.read_bytes(), journal.read_bytes()), before)
            artifact.write_bytes(original_bytes)
        adopt()
        updated = load_state(state)
        self.assertEqual(updated["phase"], "AWAITING_AUTHORIZATION")
        self.assertEqual(updated["tasks"][0]["priorReworkFindingIds"], ids)
        self.assertEqual(updated["tasks"][0]["attempt"], 0)
        self.assertTrue({name, audit} <= registered_outputs(updated, root))

    def test_prior_blocked_audit_with_recorded_rework_review(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            self._record_and_replace(root, 4, blocked=True)
            state = load_state(root / "run.state.json")
            prior = state["priorSnapshots"][-1]["tasks"][0]
            report = prior["blocker"]["implementationAuditReport"]
            self.assertEqual(report["verdict"], "BLOCKED")
            observed = {report["path"]}
            self.assertEqual(plan_ownership.verified_prior_paths(root, state, state["tasks"][0], observed), observed)

    def test_recorded_rework_checks_visible_prior_sibling_packet(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            self._record_and_replace(root, 4, dependent=True)
            state = load_state(root / "run.state.json")
            previous = state["priorSnapshots"][-1]
            sibling = previous["tasks"][1]["packet"]["path"]
            task = state["tasks"][0]
            self.assertEqual(plan_ownership.verified_prior_paths(root, state, task, {sibling}), {sibling})
            path = root / sibling
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaises(LifecycleError):
                plan_ownership.verified_prior_paths(root, state, task, {sibling})

    def test_prior_inventory_and_rework_are_controller_files_after_adoption(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            self._record_and_replace(root, 4)
            state = load_state(root / "run.state.json")
            snapshot = state["priorSnapshots"][-1]
            old = snapshot["tasks"][0]
            task = state["tasks"][0]
            report = old["blocker"]["implementationAuditReport"]["path"]
            _, files = plan_ownership._verified_inventory(root, snapshot, snapshot["packetSet"])
            self.assertEqual(len(files), 7)

            def observed(paths):
                return plan_ownership.verified_prior_paths(root, state, task, paths)

            self.assertEqual(observed(files), files)
            self.assertEqual(observed({report}), {report})
            receipts = {"work/EV-01.json", "work/EV-02.json"}
            self.assertEqual(observed(receipts | {"work/extra.json"}), receipts)
            expected = files | {report}
            self.assertEqual(observed(expected | {"work/extra.json"}), expected)
            for path in (snapshot["manifestPath"], report, old["result"]["path"], old["unappliedRework"]["path"]):
                with self.subTest(path=path):
                    original = (root / path).read_bytes()
                    (root / path).write_bytes(original + b" ")
                    with self.assertRaises(LifecycleError):
                        observed(expected)
                    (root / path).write_bytes(original)
            with patch.dict(snapshot, sourceRevision="a" * 40), self.assertRaises(LifecycleError):
                observed(files)
            with patch.dict(old["blocker"], attempt=2), self.assertRaises(LifecycleError):
                observed({report})

    def test_exhausted_last_slot_records_without_restarting(self):
        def current_fixture(root, **kwargs):
            path = helpers._write_state(root, **kwargs)
            state = json.loads(path.read_bytes())
            state.update(schemaVersion="agent-workflow-state.v4", operationLedger={})
            path.write_bytes(canonical_bytes(state) + b"\n")
            return path

        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            with patch.object(test_task_execution, "_write_state", current_fixture):
                # The legacy v4 fixture is built from v3, before signed operator policy.
                state, name = test_task_execution._prepare_rework_review(
                    Path.cwd(), occupy_first=True, schema_version=WORKFLOW_STATE_V3
                )
            before = load_state(state)
            rc, reply = _run_cli(
                [
                    "workflow",
                    "task-review-apply",
                    "--state",
                    str(state),
                    "--task",
                    "WS-01",
                    "--review",
                    name,
                    "--expected-revision",
                    str(before["stateRevision"]),
                    "--operation-id",
                    "record",
                    "--source-revision",
                    "source",
                    "--reason",
                    "plan decision",
                    "--record-rework-only",
                ]
            )
            self.assertEqual(rc, 0, reply)
            held = load_state(state)
            self.assertEqual(held["blocker"]["cause"], "task-attempt-budget-exhausted")
            self.assertEqual(held["blocker"]["attempt"], 2)
            self.assertIsNone(held["blocker"]["implementationAuditReport"])
            self.assertEqual(held["tasks"][0], {**before["tasks"][0], "blocker": held["blocker"]})

    def test_exhaustion_requires_a_plan_and_available_retry_is_unchanged(self):
        state = {
            "schemaVersion": "agent-workflow-state.v4",
            "budgets": {"maxTaskAttempts": 2, "remediationMode": "ask"},
        }
        self.assertEqual(_rework_disposition(state, {"attempt": 2}, True), "task-attempt-budget-exhausted")
        self.assertIsNone(_rework_disposition(state, {"attempt": 1}, False))
        with self.assertRaises(LifecycleError) as raised:
            _rework_disposition(state, {"attempt": 1}, True)
        self.assertEqual(raised.exception.code, "task-remediation-available")
        with self.assertRaises(LifecycleError) as raised:
            _require_no_active_sibling({"tasks": [{"id": "other", "status": "RUNNING"}]}, "WS-01")
        self.assertEqual(raised.exception.code, "task-rework-active-sibling")
