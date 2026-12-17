"""Positive and read-only contracts for an independently anchored run fixture."""

from __future__ import annotations

import json
import subprocess
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agent_lifecycle.audit import chain_verification
from agent_lifecycle.audit.chain_verification import verify_chain
from agent_lifecycle.audit.implementation import build_final_implementation_audit
from agent_lifecycle.compiler.task_packets import compile_task_packets
from agent_lifecycle.contracts.canonical import canonical_digest
from agent_lifecycle.contracts.chain_verification_schemas import ANCHOR, BUNDLE, TRUST
from agent_lifecycle.contracts.errors import LifecycleError
from agent_lifecycle.contracts.operator_signature import expected_operator_decision, verify_operator_envelope
from agent_lifecycle.contracts.operator_signature_schemas import operator_authority_marker
from agent_lifecycle.contracts.proof_validation import build_receipt_hash_chain
from agent_lifecycle.contracts.reviewer_identity_schemas import reviewer_attestation_authority
from agent_lifecycle.freeze.package_integrity import build_reviewed_plan_lock_v2
from agent_lifecycle.review.provenance import reviewer_observed_at
from agent_lifecycle.workflow.authorization import authorize_execution
from agent_lifecycle.workflow.finalization import apply_final_audit_outcome, finalize_run
from agent_lifecycle.workflow.initialization import initialize_workflow_state
from agent_lifecycle.workflow.plan_adoption import adopt_plan, start_execution
from agent_lifecycle.workflow.reviewer_gate import reviewer_decision_lineage
from agent_lifecycle.workflow.state import now_iso
from agent_lifecycle.workflow.task_start import start_task
from agent_lifecycle.workflow.task_transitions import accept_task, commit_task_result
from tests.contracts.test_operator_signature import envelope, inventory
from tests.contracts.test_operator_signature import policy as operator_policy
from tests.contracts.test_operator_signature import state as operator_state
from tests.review.test_reviewer_attestation_strict import REVIEWER, WORKER, attest, policy_for
from tests.workflow.helpers import _final_audit, _fresh_result, _review
from tests.workflow.test_operator_signature_gates import write

LINEAGE = ("runId", "packageId", "planRevision", "planDigest", "sourceRevision")


class AnchoredRunFixture:
    """Synthetic selected public roots, native final decisions, no external custody claim."""

    def __init__(
        self,
        root: Path,
        *,
        operator_required: bool,
        task_bearing: bool = False,
        operator_advisory: bool = False,
        precise_journal: bool = False,
    ) -> None:
        self.repo = root / "evidence"
        self.trust = root / "verifier" / "trust.json"
        self.anchor = self.trust.with_name("anchor.json")
        self.bundle_name = "receipts/bundle.json"
        self.bundle = {
            "schemaVersion": BUNDLE,
            "manifest": "plan/plan.manifest.json",
            "lock": "plan/plan.lock.json",
            "state": "state.json",
            "journal": "events.jsonl",
            "chain": "receipts/chain.json",
        }
        self.state_path = self.repo / self.bundle["state"]
        self.base = self._prepare_git()
        self.manifest_path = self.repo / self.bundle["manifest"]
        manifest = self._freeze(operator_required, operator_advisory, task_bearing)
        # The shared legacy fixtures also exercise partial-second signature windows.
        journal_clock = (
            nullcontext() if precise_journal else patch("agent_lifecycle.workflow.state.now_iso", lambda **_: now_iso())
        )
        with journal_clock:
            self._start(operator_required, precise_journal)
            self._complete_task(task_bearing)
            self._finish(operator_required, task_bearing)
        self.value = self.read(self.bundle["state"])
        write(self.repo / self.bundle_name, self.bundle)
        operator = manifest.get("operatorSignaturePolicy")
        write(
            self.trust,
            {
                "schemaVersion": TRUST,
                "reviewerPolicyDigest": canonical_digest(manifest["reviewerAttestationPolicy"]),
                "operatorPolicyDigest": canonical_digest(operator) if operator is not None else None,
            },
        )
        self.paths = self._paths(manifest, operator_required)
        self.rebuild_chain()
        self.refresh_anchor()

    def _prepare_git(self) -> str:
        self.repo.mkdir(parents=True)
        (self.repo / ".gitignore").write_text(
            "plan/\nreceipts/\nwork/\nstate.json\nstate.json.storage/\nevents.jsonl\n", encoding="utf-8"
        )
        (self.repo / "src").mkdir()
        (self.repo / "src/example.py").write_text("value = 1\n", encoding="utf-8")
        self._git("init", "-q")
        self._git("add", ".gitignore", "src/example.py")
        self._git(
            "-c", "user.name=ALK Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Baseline"
        )
        return self._git("rev-parse", "HEAD").strip()

    def _git(self, *args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True, timeout=30)

    def _freeze(self, required: bool, advisory: bool, typed: bool) -> dict:
        base = Path(__file__).resolve().parents[1]
        seed = base / "freeze/fixtures/release-2-17-canonical-v2-plan-package/plan.manifest.json"
        manifest = json.loads(seed.read_bytes())
        manifest.pop("releaseTarget")
        roles = ["freeze", "task-review:WS-01", "final-audit"]
        if typed:
            roles += ["implementation-audit:WS-01", "final-implementation-audit"]
            manifest["implementationAudit"] = {"required": True, "finalRequired": True}
        policy = policy_for(*roles)
        manifest.update(
            package={"id": "strict-archive", "planArtifactRoot": "plan", "artifactRoot": "work"},
            author={"id": WORKER[0], "runId": WORKER[1], "surface": "test"},
            baseRevision={"sha": self.base, "ref": "fixture"},
            planFiles=sorted([self.bundle["manifest"], "plan/plan-review.json", "plan/acceptance-criteria.md"]),
            planReview={
                "report": "plan/plan-review.json",
                "required": True,
                "verdict": "READY_TO_FREEZE",
                "reviewedRevision": manifest["planRevision"],
            },
            orchestration={"startMode": "approval-required", "maxTaskAttempts": 2},
            reviewerAttestationPolicy=policy,
            reviewerAttestationAuthority=reviewer_attestation_authority(policy),
        )
        manifest["workstreams"][0].update(owner="worker", reviewer="reviewer", plannedItems=["Do the work"])
        if required or advisory:
            operator = operator_policy()
            operator["mode"] = "required" if required else "advisory"
            manifest["operatorSignaturePolicy"] = operator
            if required:
                manifest["operatorSignatureAuthority"] = operator_authority_marker(operator)
                manifest["packageIntegrity"]["allowedUnlistedFiles"].append("operator-freeze-signature.json")
                write(self.repo / "plan/operator-freeze-signature.json", envelope(manifest))
        write(self.manifest_path, manifest)
        criteria = base / "planning/fixtures/canonical-acceptance-criteria.md"
        (self.repo / "plan/acceptance-criteria.md").write_bytes(criteria.read_bytes())
        digest = canonical_digest(manifest)
        review = {
            "schemaVersion": "agent-plan-review.v1",
            "packageId": "strict-archive",
            "reviewedPlanHash": digest,
            "planRevision": manifest["planRevision"],
            "reviewId": "plan-review",
            "fullReview": True,
            "findings": [],
            "verdict": "READY_TO_FREEZE",
            "reviewer": REVIEWER,
        }
        lineage = {
            "packageId": "strict-archive",
            "planRevision": manifest["planRevision"],
            "sourceRevision": self.base,
            "planDigest": digest,
        }
        report = self._attest(policy, review, "freeze", lineage)
        write(self.repo / "plan/plan-review.json", report)
        lock = build_reviewed_plan_lock_v2(
            manifest,
            report,
            review_path="plan/plan-review.json",
            review_sha256=self.digest("plan/plan-review.json"),
            repository_root=self.repo,
        )
        write(self.repo / self.bundle["lock"], lock)
        compile_task_packets(self.manifest_path, repository_root=self.repo, write=True)
        return manifest

    def _start(self, operator_required: bool, fractional_grant: bool) -> None:
        initialize_workflow_state(self.state_path, run_id="run", package_id="strict-archive")
        adopt_plan(
            self.state_path,
            manifest_path=self.manifest_path,
            operation_id="adopt",
            expected_revision=1,
            source_revision=self.base,
            reset_tasks=False,
            start_mode="approval-required",
        )
        current = self.read("state.json")
        observed = datetime.now(UTC)
        observed = observed.replace(microsecond=max(2, observed.microsecond))
        issued = observed - timedelta(microseconds=1) if fractional_grant else observed.replace(microsecond=0)
        receipt = {
            **{key: current[key] for key in (*LINEAGE, "stateRevision")},
            "schemaVersion": "agent-workflow-authorization-receipt.v1",
            "status": "PASS",
            "decision": "ALLOW",
            "authorizationId": "test-grant",
            "authorizedBy": "fixture-operator",
            "issuedAt": issued.isoformat(),
            "expiresAt": (issued + timedelta(minutes=5)).isoformat(),
        }
        receipt["receiptDigest"] = canonical_digest(receipt)
        path = "receipts/authorization.json"
        write(self.repo / path, receipt)
        if operator_required:
            write(
                self.repo / (path + ".operator-signature.json"),
                envelope(current, "authorize", operation_id="grant", subject=receipt),
            )
        if fractional_grant:

            class GrantClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return observed.astimezone(tz)

            with (
                patch("agent_lifecycle.contracts.workflow_authorization_schemas.datetime", GrantClock),
                patch("agent_lifecycle.workflow.state.datetime", GrantClock),
            ):
                authorize_execution(self.state_path, receipt_path=path, **self._operation("grant"))
        else:
            authorize_execution(self.state_path, receipt_path=path, **self._operation("grant"))
        start_execution(self.state_path, **self._operation("run-start"))
        start_task(self.state_path, task_id="WS-01", **self._operation("task-start"))

    def _operation(self, name: str) -> dict:
        current = self.read("state.json")
        return {
            "operation_id": name,
            "expected_revision": current["stateRevision"],
            "source_revision": self.base,
            "reason": "Isolated signed fixture",
        }

    @staticmethod
    def _attest(policy: dict, report: dict, phase: str, lineage: dict) -> dict:
        return attest(policy, report, phase=phase, lineage=lineage, observed=reviewer_observed_at())

    def _complete_task(self, typed: bool) -> None:
        current = self.read("state.json")
        task = current["tasks"][0]
        (self.repo / "src/example.py").write_text("value = 2\n", encoding="utf-8")
        result = _fresh_result(self.repo, self.state_path, attempt=1)
        result.update(actor=WORKER[0], actorRunId=WORKER[1], taskPacketHash=task["packet"]["sha256"])
        result_path = task["artifactPaths"]["result"].replace("{attempt}", "1")
        review_path = task["artifactPaths"]["review"].replace("{attempt}", "1")
        write(self.repo / result_path, result)
        commit_task_result(
            self.state_path,
            task_id="WS-01",
            result_path=result_path,
            **self._operation("task-result"),
        )
        current = self.read("state.json")
        task = current["tasks"][0]
        lineage = reviewer_decision_lineage(current, task)
        policy = current["reviewerAttestationPolicy"]
        review = _review(attempt=1, result_hash=task["result"]["sha256"], plan_digest=current["planDigest"])
        review.update(reviewer=REVIEWER, taskPacketHash=task["packet"]["sha256"])
        report = self._attest(policy, review, "task-review", lineage)
        write(self.repo / review_path, report)
        typed_path = None
        if typed:
            typed_path = self._typed_task_report(current, task, lineage)
        operation = self._operation("task-accept")
        operation.pop("source_revision")
        accept_task(
            self.state_path,
            task_id="WS-01",
            review_path=review_path,
            implementation_audit_path=typed_path,
            **operation,
        )

    def _typed_task_report(self, current: dict, task: dict, lineage: dict) -> str:
        typed_path = "receipts/task-audit.json"
        audit = {
            **{key: current[key] for key in LINEAGE},
            "schemaVersion": "agent-implementation-audit-report.v1",
            "taskId": task["id"],
            "attempt": task["attempt"],
            "status": "PASS",
            "verdict": "ACCEPTED",
            "findings": [],
            "blockers": [],
            "auditor": REVIEWER,
            "productionPromotionClaimed": False,
        }
        signed = self._attest(current["reviewerAttestationPolicy"], audit, "implementation-audit", lineage)
        signed["reportDigest"] = canonical_digest(signed)
        write(self.repo / typed_path, signed)
        return typed_path

    def _finish(self, operator_required: bool, typed: bool) -> None:
        current = self.read("state.json")
        policy = current["reviewerAttestationPolicy"]
        audit = _final_audit()
        lineage = {key: current[key] for key in LINEAGE}
        audit.update(**lineage, verdict="ACCEPTED", taskIds=[], findingIds=[], auditor=REVIEWER)
        audit["completionSignal"].update(lineage)
        audit = self._attest(policy, audit, "final-audit", reviewer_decision_lineage(current))
        path = "receipts/final-review.json"
        write(self.repo / path, audit)
        apply_final_audit_outcome(
            self.state_path,
            final_audit_path=path,
            verdict="ACCEPTED",
            **self._operation("outcome"),
        )
        current = self.read("state.json")
        if operator_required:
            write(
                self.repo / (path + ".operator-signature.json"),
                envelope(current, "accept", operation_id="finish", subject=audit),
            )
        typed_path = None
        if typed:
            typed_path = "receipts/final-implementation.json"
            aggregate = build_final_implementation_audit(
                manifest_path=self.manifest_path,
                state_path=self.state_path,
                report_paths=["receipts/task-audit.json"],
                auditor_id=REVIEWER["id"],
                auditor_surface=REVIEWER["surface"],
            )
            aggregate["auditor"] = REVIEWER
            aggregate.pop("auditDigest")
            aggregate = self._attest(
                policy, aggregate, "final-implementation-audit", reviewer_decision_lineage(current)
            )
            aggregate["auditDigest"] = canonical_digest(aggregate)
            write(self.repo / typed_path, aggregate)
        finalize_run(
            self.state_path,
            final_audit_path=path,
            final_implementation_audit_path=typed_path,
            proof_path="receipts/proof.json",
            **self._operation("finish"),
        )

    def _paths(self, manifest: dict, operator_required: bool) -> set[str]:
        value = self.value
        paths = set(manifest["planFiles"]) | {self.bundle[k] for k in ("state", "lock", "journal")}
        paths.update({"receipts/authorization.json", "receipts/final-review.json", "receipts/proof.json"})
        paths.add(value["packetSet"]["path"])
        storage_root = value["storage"]["root"]
        for snapshot in value["priorSnapshots"]:
            paths.add(f"{storage_root}/{snapshot['path']}")
        for task in value["tasks"]:
            paths.update(task[field]["path"] for field in ("packet", "result", "review"))
            paths.update(
                f"{storage_root}/{task[field]['path']}" for field in ("ownershipReceipt", "resultChangeSetEvidence")
            )
            if "implementationAuditReport" in task:
                paths.add(task["implementationAuditReport"]["path"])
        if "finalImplementationAudit" in value:
            paths.add(value["finalImplementationAudit"]["path"])
        if operator_required:
            paths |= {
                "plan/operator-freeze-signature.json",
                "receipts/authorization.json.operator-signature.json",
                "receipts/final-review.json.operator-signature.json",
            }
        return paths

    def read(self, path: str) -> dict:
        return json.loads((self.repo / path).read_bytes())

    def digest(self, path: str) -> str:
        return sha256((self.repo / path).read_bytes()).hexdigest()

    def rebuild_chain(self) -> None:
        chain = build_receipt_hash_chain(
            [{"path": path, "digest": self.digest(path)} for path in sorted(self.paths)],
            chain_id="test-run",
            lineage={key: self.value[key] for key in LINEAGE},
        )
        write(self.repo / self.bundle["chain"], chain)

    def refresh_anchor(self) -> None:
        selected = {
            "schemaVersion": ANCHOR,
            "runId": self.value["runId"],
            "packageId": self.value["packageId"],
            "sourceRevision": self.value["sourceRevision"],
            "planDigest": self.value["planDigest"],
            "terminalRevision": self.value["stateRevision"],
            "terminalPhase": "COMPLETE",
            "trustConfigSha256": sha256(self.trust.read_bytes()).hexdigest(),
            "bundleSha256": self.digest(self.bundle_name),
            **{key + "Sha256": self.digest(self.bundle[key]) for key in ("lock", "journal", "state", "chain")},
        }
        write(self.anchor, selected)

    def verify(self) -> dict:
        return verify_chain(self.repo, self.bundle_name, trust_config_path=self.trust, anchor_path=self.anchor)


class ChainVerificationTests(TestCase):
    def test_optional_final_implementation_audit_requires_consistent_absence(self):
        with TemporaryDirectory() as temp:
            snapshot = chain_verification._Snapshot(Path(temp))
            check = chain_verification._verify_final_implementation_receipt
            timestamp = "2026-01-01T12:00:00Z"
            check(snapshot, {}, {}, {}, {}, earliest=timestamp, latest=timestamp)
            with self.assertRaises(LifecycleError) as caught:
                check(snapshot, {}, {}, {"finalImplementationAudit": {}}, {}, earliest=timestamp, latest=timestamp)
            self.assertEqual(caught.exception.code, "chain-final-implementation-mismatch")

    def test_admission_time_includes_the_valid_window_endpoints(self):
        check = chain_verification._verify_admission_window
        first = "2026-01-01T12:00:00Z"
        last = "2026-01-01T12:00:02Z"
        for observed in (first, "2026-01-01T12:00:01Z", last):
            admission = {"observedAt": observed}
            receipt = {"reviewerAdmission": admission}
            with self.subTest(observed=observed):
                self.assertEqual(check(receipt, earliest=first, latest=last), admission)
                self.assertEqual(check(receipt, latest=last), admission)
        for observed in ("2026-01-01T11:59:59Z", "2026-01-01T12:00:03Z"):
            receipt = {"reviewerAdmission": {"observedAt": observed}}
            with self.subTest(observed=observed), self.assertRaises(LifecycleError) as caught:
                check(receipt, earliest=first, latest=last)
            self.assertEqual(caught.exception.code, "chain-reviewer-admission-outside-journal-window")

    def test_fractional_journal_window_uses_reviewer_observation_second(self):
        check = chain_verification._verify_admission_window
        first = "2026-01-01T12:00:00.900000Z"
        last = "2026-01-01T12:00:01.100000Z"
        for observed, code in (
            ("2026-01-01T12:00:00Z", None),
            ("2026-01-01T12:00:01Z", None),
            ("2026-01-01T11:59:59Z", "chain-reviewer-admission-outside-journal-window"),
            ("2026-01-01T12:00:02Z", "chain-reviewer-admission-outside-journal-window"),
            (first, "reviewer-provenance-shape-invalid"),
        ):
            admission = {"observedAt": observed}
            receipt = {"reviewerAdmission": admission}
            with self.subTest(observed=observed):
                if code is None:
                    self.assertEqual(check(receipt, earliest=first, latest=last), admission)
                else:
                    with self.assertRaises(LifecycleError) as caught:
                        check(receipt, earliest=first, latest=last)
                    self.assertEqual(caught.exception.code, code)

    def test_journal_timestamp_rejects_noncanonical_values(self):
        for value in (None, "2026-01-01T12:00:00.0000000Z", "2026-01-01T12:00:00.000000+00:00", "2026-02-30T12:00:00Z"):
            with self.subTest(value=value), self.assertRaises(LifecycleError) as caught:
                chain_verification._journal_time(value)
            self.assertEqual(caught.exception.code, "chain-journal-timestamp-invalid")

    def test_journal_payload_must_be_an_object(self):
        with self.assertRaises(LifecycleError) as caught:
            chain_verification._verify_checkpoint_scope({"payload": None})
        self.assertEqual(caught.exception.code, "chain-journal-payload-invalid")

    def test_archived_authorization_uses_journal_precision_for_issuance_and_adoption(self):
        instant = "2026-01-01T12:00:00Z"
        identity = {"path": "grant.json"}
        state = {
            "runId": "run",
            "packageId": "package",
            "planRevision": 1,
            "planDigest": "plan",
            "sourceRevision": "source",
        }
        events = [
            {"recordedAt": instant},
            {"recordedAt": instant, "stateRevision": 3, "payload": {"authorizationReceipt": identity}},
            {"recordedAt": instant, "payload": {"previousPhase": "READY", "phase": "RUNNING"}},
        ]
        receipt = {
            **state,
            "stateRevision": 2,
            "schemaVersion": "agent-workflow-authorization-receipt.v1",
            "status": "PASS",
            "decision": "ALLOW",
            "authorizationId": "local-grant",
            "authorizedBy": "test",
            "expiresAt": "2026-01-01T12:00:03Z",
        }
        state["authorization"] = {
            "authorizationReceipt": identity,
            "granted": True,
            "grantedBy": "test",
            "expiresAt": receipt["expiresAt"],
        }
        check = chain_verification._verify_authorization_receipts
        with TemporaryDirectory() as temp:
            snapshot = chain_verification._Snapshot(Path(temp))
            before_grant = "2026-01-01T12:00:00.899999Z"
            exact_grant = "2026-01-01T12:00:00.900000Z"
            after_grant = "2026-01-01T12:00:00.900001Z"
            future_code = "chain-authorization-issued-after-grant"
            time_order = "chain-execution-time-order"
            receipt_precision = "chain-authorization-receipt-time-precision"
            exact_second = "2026-01-01T12:00:00.000000Z"
            for adopted, grant, started, issued, code in (
                (instant, instant, instant, "2026-01-01T11:59:59Z", None),
                (instant, instant, instant, instant, None),
                (instant, instant, instant, "2026-01-01T13:00:00.900000+01:00", None),
                (instant, instant, instant, "2026-01-01T12:00:01Z", future_code),
                (before_grant, exact_grant, exact_grant, before_grant, None),
                (exact_grant, exact_grant, exact_grant, exact_grant, None),
                (exact_grant, exact_grant, exact_grant, "2026-01-01T12:00:00.9000000Z", None),
                (before_grant, exact_grant, exact_grant, after_grant, future_code),
                (before_grant, exact_grant, exact_grant, "2026-01-01T12:00:00.9000001Z", receipt_precision),
                (before_grant, exact_grant, exact_grant, "2026-01-01T12:00:00,9000001Z", receipt_precision),
                (before_grant, exact_grant, exact_grant, "2026-01-01T12:00:00.9-00:00:00.1", receipt_precision),
                (before_grant, exact_grant, exact_grant, "2026-01-01T12:00:00.9-00:00:00.100000", receipt_precision),
                (before_grant, exact_grant, exact_grant, "2026-01-01T12:00:00.9Z:00.100000", receipt_precision),
                (after_grant, exact_grant, exact_grant, before_grant, time_order),
                (exact_grant, exact_second, exact_second, instant, time_order),
                (instant, exact_second, exact_grant, before_grant, future_code),
                (instant, instant, before_grant, exact_grant, time_order),
                (exact_grant, instant, after_grant, exact_grant, None),
            ):
                events[0]["recordedAt"] = adopted
                events[1]["recordedAt"] = grant
                events[2]["recordedAt"] = started
                body = {**receipt, "issuedAt": issued}
                body["receiptDigest"] = canonical_digest(body)
                with (
                    self.subTest(adopted=adopted, grant=grant, started=started, issued=issued),
                    patch.object(snapshot, "identity", return_value=("grant.json", body)),
                ):
                    if code is None:
                        check(snapshot, state, events)
                    else:
                        error_type = chain_verification._Incomplete if code == receipt_precision else LifecycleError
                        with self.assertRaises(error_type) as caught:
                            check(snapshot, state, events)
                        self.assertEqual(caught.exception.code, code)
            events[0]["recordedAt"] = instant
            events[1]["recordedAt"] = events[2]["recordedAt"] = exact_grant
            for issued, expires in (
                (instant, "2026-01-01T12:00:03.0000001Z"),
                (instant, "2026-01-01T12:00:03+00:00:00.100000"),
                (instant, "2026-01-01T12:00:03Z:00.100000"),
                (instant, "2026-01-01T12:00:00.9000001Z"),
                (exact_grant, "2026-01-01T12:00:00.9000001Z"),
            ):
                body = {**receipt, "issuedAt": issued, "expiresAt": expires}
                body["receiptDigest"] = canonical_digest(body)
                with (
                    self.subTest(issued=issued, expires=expires),
                    patch.object(snapshot, "identity", return_value=("grant.json", body)),
                    self.assertRaises(chain_verification._Incomplete) as caught,
                ):
                    check(snapshot, state, events)
                self.assertEqual(caught.exception.code, receipt_precision)
            for issued, expires, code in (
                ("2026-01-01T11:59:59.0000001Z", instant, "authorization-expired"),
                ("0001-01-01T00:00:00.000000+01:00", receipt["expiresAt"], "invalid-authorization-receipt"),
                (instant, "9999-12-31T23:59:59.999999-01:00", "invalid-authorization-receipt"),
            ):
                body = {**receipt, "issuedAt": issued, "expiresAt": expires}
                body["receiptDigest"] = canonical_digest(body)
                with (
                    self.subTest(issued=issued, expires=expires),
                    patch.object(snapshot, "identity", return_value=("grant.json", body)),
                    self.assertRaises(LifecycleError) as caught,
                ):
                    check(snapshot, state, events)
                self.assertEqual(caught.exception.code, code)
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_execution_window_requires_live_grant(self):
        start = datetime(2026, 1, 1, 12, tzinfo=UTC)
        event = {"recordedAt": "2026-01-01T12:00:00Z", "payload": {"previousPhase": "READY", "phase": "RUNNING"}}
        check = chain_verification._verify_execution_window
        check([event], authorized_at=start, issued_at=start, expires_at="2026-01-01T12:00:01Z")
        with self.assertRaises(LifecycleError) as caught:
            check([event], authorized_at=start, issued_at=start, expires_at="2026-01-01T12:00:00Z")
        self.assertEqual(caught.exception.code, "authorization-expired")
        with self.assertRaises(LifecycleError) as later:
            check(
                [event, {"recordedAt": "2026-01-01T12:00:01Z"}],
                authorized_at=start,
                issued_at=start,
                expires_at="2026-01-01T12:00:01Z",
            )
        self.assertEqual(later.exception.code, "authorization-expired")

    def test_fractional_execution_window_compares_exact_order_and_expiry(self):
        start = datetime(2026, 1, 1, 12, 0, 0, 100_000, tzinfo=UTC)
        deadline = "2026-01-01T12:00:00.900000Z"
        check = chain_verification._verify_execution_window
        event = {"payload": {"previousPhase": "READY", "phase": "RUNNING"}, "recordedAt": "2026-01-01T12:00:00.200000Z"}
        check(
            [event, {"recordedAt": "2026-01-01T12:00:00.899999Z"}],
            authorized_at=start,
            issued_at=start,
            expires_at=deadline,
        )
        for recorded, code in (
            ("2026-01-01T12:00:00.900000Z", "authorization-expired"),
            ("2026-01-01T12:00:00.199999Z", "chain-execution-time-order"),
        ):
            with self.subTest(recorded=recorded), self.assertRaises(LifecycleError) as caught:
                check([event, {"recordedAt": recorded}], authorized_at=start, issued_at=start, expires_at=deadline)
            self.assertEqual(caught.exception.code, code)
        legacy = {**event, "recordedAt": "2026-01-01T12:00:00Z"}
        with self.assertRaises(chain_verification._Incomplete) as caught:
            check([legacy], authorized_at=start.replace(microsecond=0), issued_at=start, expires_at=deadline)
        self.assertEqual(caught.exception.code, "chain-authorization-time-precision")
        with self.assertRaises(LifecycleError) as caught:
            check([legacy], authorized_at=datetime.fromisoformat(deadline), issued_at=start, expires_at=deadline)
        self.assertEqual(caught.exception.code, "authorization-expired")
        with self.assertRaises(LifecycleError) as caught:
            check(
                [event, legacy, {"recordedAt": "2026-01-01T12:00:00.199999Z"}],
                authorized_at=start,
                issued_at=start,
                expires_at="2026-01-01T12:00:01Z",
            )
        self.assertEqual(caught.exception.code, "chain-execution-time-order")
        final_time = "2026-01-01T12:00:00.950000Z"
        prior = check(
            [event, legacy, {"recordedAt": final_time}],
            authorized_at=start,
            issued_at=start,
            expires_at="2026-01-01T12:00:01Z",
        )
        self.assertEqual(prior, datetime.fromisoformat(event["recordedAt"]))
        observation = chain_verification._operator_event_observation(final_time, prior)
        with self.assertRaises(LifecycleError) as caught:
            chain_verification._operator_observation_sample(observation, start, prior)
        self.assertEqual(caught.exception.code, "chain-operator-signature-mismatch")

    def test_fractional_operator_window_distinguishes_legacy_and_exact_observations(self):
        second = datetime(2026, 1, 1, 12, tzinfo=UTC)
        start = second.replace(microsecond=100_000)
        expiry = second.replace(microsecond=900_000)
        check = chain_verification._operator_observation_sample
        legacy = chain_verification._operator_event_observation("2026-01-01T12:00:00Z", start)
        self.assertEqual(legacy, (second, second.replace(microsecond=999_999)))
        self.assertEqual(check(legacy, start, expiry), (start, False))
        self.assertEqual(check((start, start), start, expiry), (start, True))
        for invalid in (second, expiry):
            with self.subTest(invalid=invalid), self.assertRaises(LifecycleError) as caught:
                check((invalid, invalid), start, expiry)
            self.assertEqual(caught.exception.code, "chain-operator-signature-mismatch")

    def test_exact_journal_time_does_not_establish_operator_admission_instant(self):
        state = operator_state()
        subject = {"authorizationId": "test-grant"}
        valid_from = "2026-01-01T12:00:00.500000Z"
        recorded_at = "2026-01-01T12:00:01.100000Z"
        signature = envelope(state, "authorize", operation_id="grant", subject=subject, validFrom=valid_from)
        expected = expected_operator_decision(state, "authorize", operation_id="grant", subject=subject)
        policy = state["operatorSignaturePolicy"]
        admitted = verify_operator_envelope(policy, signature, expected, observed_at=valid_from)
        self.assertTrue(admitted["signatureVerified"])
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve(strict=True)
            path = "operator-signature.json"
            write(root / path, signature)
            raw = (root / path).read_bytes()
            admitted["artifact"] = {"path": path, "bytes": len(raw), "sha256": sha256(raw).hexdigest()}
            snapshot = chain_verification._Snapshot(root)
            legacy = "2026-01-01T12:00:00Z"
            execution = {"recordedAt": legacy, "payload": {"previousPhase": "READY", "phase": "RUNNING"}}
            for terminal in (legacy, recorded_at):
                final_prior = chain_verification._verify_execution_window(
                    [execution, {"recordedAt": legacy}, {"recordedAt": terminal}],
                    authorized_at=datetime.fromisoformat(legacy),
                    issued_at=datetime.fromisoformat("2026-01-01T12:00:00.600000Z"),
                    expires_at="2026-01-01T12:00:03Z",
                )
                observation = chain_verification._operator_event_observation(terminal, final_prior)
                with self.subTest(terminal=terminal), self.assertRaises(chain_verification._Incomplete) as caught:
                    chain_verification._signature(snapshot, path, policy, expected, observation, admitted)
                self.assertEqual(caught.exception.code, "chain-operator-time-precision")
            with self.assertRaises(LifecycleError) as caught:
                chain_verification._signature(snapshot, path, policy, expected, observation, {})
            self.assertEqual(caught.exception.code, "chain-operator-signature-mismatch")
            fully_covered = chain_verification._operator_event_observation(
                recorded_at, datetime.fromisoformat(valid_from)
            )
            chain_verification._signature(snapshot, path, policy, expected, fully_covered, admitted)
            self.assertEqual((root / path).read_bytes(), raw)

    def test_both_roots_are_verified_with_zero_writes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve(strict=True)
            fixture = AnchoredRunFixture(root, operator_required=True, task_bearing=True, precise_journal=True)
            journal = (fixture.repo / fixture.bundle["journal"]).read_bytes().splitlines()
            adoption, grant = (json.loads(row) for row in journal[:2])
            recorded = datetime.fromisoformat(grant["recordedAt"])
            issued = datetime.fromisoformat(fixture.read("receipts/authorization.json")["issuedAt"])
            self.assertEqual(recorded - issued, timedelta(microseconds=1))
            self.assertEqual(recorded.replace(microsecond=0), issued.replace(microsecond=0))
            before = inventory(root)
            with (
                patch("subprocess.Popen", side_effect=AssertionError("offline verifier launched a process")),
                patch("socket.socket", side_effect=AssertionError("offline verifier opened a socket")),
                patch("tempfile.gettempdir", side_effect=AssertionError("offline verifier probed a temp directory")),
                patch.object(chain_verification, "_signature", wraps=chain_verification._signature) as signatures,
            ):
                result = fixture.verify()
            self.assertEqual(result["exitCode"], 0, result)
            self.assertIn({"check": "operator-signatures", "status": "VERIFIED"}, result["checks"])
            freeze_observed = fixture.read(fixture.bundle["lock"])["reviewerAdmission"]["observedAt"]
            self.assertEqual(
                signatures.call_args_list[0].args[4],
                (datetime.fromisoformat(freeze_observed), datetime.fromisoformat(adoption["recordedAt"])),
            )
            self.assertEqual(inventory(root), before)

    def test_disabled_operator_profile_is_explicitly_not_applicable(self):
        with TemporaryDirectory() as temp:
            fixture = AnchoredRunFixture(Path(temp).resolve(strict=True), operator_required=False)
            check = chain_verification._verify_admission_window
            with patch.object(chain_verification, "_verify_admission_window", wraps=check) as probe:
                result = fixture.verify()
            self.assertEqual(result["exitCode"], 0, result)
            self.assertEqual(probe.call_count, 3)
            self.assertIn(
                {
                    "check": "operator-signatures",
                    "status": "NOT_APPLICABLE",
                    "reason": "operator-signature-profile-disabled",
                },
                result["checks"],
            )
