from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
try:
    from .helpers import (
        _apply_accepted_audit,
        _completion_signal,
        _final_audit,
        _gate,
        _initialize_managed_git_state,
        _write_canonical_fixture,
        _write_state,
    )
except ImportError:
    from helpers import (
        _apply_accepted_audit,
        _completion_signal,
        _final_audit,
        _gate,
        _initialize_managed_git_state,
        _write_canonical_fixture,
        _write_state,
    )

from agent_lifecycle.contracts import LifecycleError, canonical_digest, write_json_create  # noqa: E402
from agent_lifecycle.contracts.workflow_finalization_types import FinalizationProof  # noqa: E402
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3, WORKFLOW_STATE_V7  # noqa: E402
from agent_lifecycle.specification import build_completion_gate_receipt  # noqa: E402
from agent_lifecycle.workflow.audit_evidence import release_current_tree_digest  # noqa: E402
from agent_lifecycle.workflow.finalization import (  # noqa: E402
    _capture_release_current_tree,
    _evaluate_lifecycle_control_stop,
    finalize_run,
)


class WorkflowFinalizationTests(unittest.TestCase):
    def test_release_digest_requires_v7_final_audit(self) -> None:
        for version, phase, code in (
            (WORKFLOW_STATE_V3, "FINAL_AUDIT", "release-tree-version-required"),
            (WORKFLOW_STATE_V7, "RUNNING", "invalid-phase"),
        ):
            with self.subTest(version=version, phase=phase), tempfile.TemporaryDirectory() as tmp:
                path = _write_state(Path(tmp), phase=phase, schema_version=version)
                before = path.read_bytes()
                with self.assertRaises(LifecycleError) as error:
                    release_current_tree_digest(path)
                self.assertEqual(error.exception.code, code)
                self.assertEqual(path.read_bytes(), before)

    def test_opted_in_validation_ladder_accepts_fresh_release_full_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            state, catalog, lock = _prepare_validation_ladder(root, state_path)
            source_revision = state["sourceRevision"]
            manifest_digest = state["planDigest"]
            (root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
            audit = _final_audit()
            audit["planDigest"] = manifest_digest
            audit["completionSignal"]["planDigest"] = manifest_digest
            audit["completionSignal"]["sourceRevision"] = source_revision
            _apply_accepted_audit(
                state_path, audit, path="work/final/final-audit.json", operation_id="finalize-opted-in-pass"
            )
            state = json.loads(state_path.read_bytes())
            note = root / "work/final/ignored-product.txt"
            note.write_bytes(b"one")
            current = _capture_release_current_tree(
                root, source_revision=source_revision, state=state, state_path=state_path
            )
            journal = root / state["eventLog"]
            before = state_path.read_bytes(), journal.read_bytes()
            digest = release_current_tree_digest(state_path)
            self.assertEqual(digest, current["currentTreeDigest"])
            note.write_bytes(b"two")
            self.assertNotEqual(release_current_tree_digest(state_path), digest)
            note.write_bytes(b"one")
            self.assertEqual(release_current_tree_digest(state_path), digest)
            self.assertEqual(before, (state_path.read_bytes(), journal.read_bytes()))
            receipt_body = {
                "schemaVersion": "agent-release-full-validation-receipt.v1",
                "status": "PASS",
                "sourceRevision": source_revision,
                "currentTreeDigest": digest,
                "planDigest": manifest_digest,
                "planLockDigest": canonical_digest(lock),
                "catalogDigest": catalog["catalogDigest"],
                "requiredCheckIds": ["release-full"],
                "passedCheckIds": ["release-full"],
                "gateEvidenceDigests": ["4" * 64],
                "completedAt": "2026-08-31T00:00:00Z",
                "blockers": [],
                "productionPromotionClaimed": False,
            }
            write_json_create(
                root / "work/final/release-full.json",
                {**receipt_body, "receiptDigest": canonical_digest(receipt_body)},
            )

            options = dict(
                operation_id="finalize-opted-in-pass",
                expected_revision=2,
                source_revision=source_revision,
                final_audit_path="work/final/final-audit.json",
                proof_path="work/final/proof.json",
                release_full_receipt_path="work/final/release-full.json",
                reason="done",
            )

            with self.assertRaises(LifecycleError) as overlap:
                finalize_run(state_path, **{**options, "proof_path": options["release_full_receipt_path"]})
            self.assertEqual(overlap.exception.code, "release-receipt-conflict")
            note.write_bytes(b"two")
            with self.assertRaises(LifecycleError) as rejected:
                finalize_run(state_path, **options)
            self.assertEqual(rejected.exception.code, "release-full-validation-invalid")
            self.assertEqual(before, (state_path.read_bytes(), journal.read_bytes()))
            self.assertFalse((root / options["proof_path"]).exists())
            note.write_bytes(b"one")
            self.assertIn("work/final/ignored-product.txt", current["changedFiles"])
            self.assertIn(options["final_audit_path"], current["changedFiles"])
            self.assertIn(options["final_audit_path"] + ".operator-signature.json", current["changedFiles"])
            from unittest.mock import patch

            from agent_lifecycle.workflow import audit_evidence

            verify = audit_evidence.verified_release_paths
            calls = 0

            def concurrent_edit(*args):
                nonlocal calls
                calls += 1
                verified = verify(*args)
                if calls == 2:
                    note.write_bytes(b"new")
                return verified

            with (
                patch.object(audit_evidence, "verified_release_paths", concurrent_edit),
                self.assertRaises(LifecycleError) as race,
            ):
                finalize_run(state_path, **options)
            self.assertEqual(race.exception.code, "release-full-validation-tree-race")
            self.assertEqual(calls, 2)
            self.assertEqual(before, (state_path.read_bytes(), journal.read_bytes()))
            self.assertFalse((root / options["proof_path"]).exists())
            note.write_bytes(b"one")
            payload = finalize_run(state_path, **options)
            self.assertEqual(payload["phase"], "COMPLETE")
            proof = json.loads((root / "work/final/proof.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["releaseFullValidation"]["receipt"]["path"], "work/final/release-full.json")

    def test_opted_in_validation_ladder_requires_release_full_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            state, _, _ = _prepare_validation_ladder(root, state_path)
            audit = _final_audit()
            audit["planDigest"] = state["planDigest"]
            audit["completionSignal"].update(planDigest=state["planDigest"], sourceRevision=state["sourceRevision"])
            _apply_accepted_audit(state_path, audit, operation_id="finalize-opted-in")

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-opted-in",
                    expected_revision=2,
                    source_revision=state["sourceRevision"],
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "release-full-validation-required")

    def test_enforced_control_stop_requires_finalize_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["status"] = "ACCEPTED"
            state["lifecycleControl"] = {
                "level": "ENFORCED",
                "source": "frozen-plan",
                "planDigest": state["planDigest"],
                "planRevision": state["planRevision"],
            }

            with self.assertRaises(LifecycleError) as raised:
                _evaluate_lifecycle_control_stop(
                    state,
                    final_audit={"status": "PASS", "planDigest": state["planDigest"]},
                    final_proof={
                        "schemaVersion": "agent-run-final-proof.v1",
                        "runId": state["runId"],
                        "planDigest": state["planDigest"],
                    },
                )

            self.assertEqual(raised.exception.code, "lifecycle-gate-blocked")

    def test_direct_finalization_without_applied_outcome_is_legacy_only(self) -> None:
        def finalize(path: Path) -> None:
            finalize_run(
                path,
                operation_id="finalize-direct",
                expected_revision=1,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                reason="check direct finalization",
            )

        for schema in (WORKFLOW_STATE_V3, WORKFLOW_STATE_V7):
            with self.subTest(schema=schema), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = _write_state(root, phase="FINAL_AUDIT", schema_version=schema)
                _accept_only_task(path)
                write_json_create(root / "final/final-audit.json", _final_audit())
                before = path.read_bytes()

                proof_path = root / "final/proof.json"
                if schema == WORKFLOW_STATE_V3:
                    finalize(path)
                    self.assertEqual(json.loads(proof_path.read_bytes()).keys(), FinalizationProof.__required_keys__)
                else:
                    with self.assertRaises(LifecycleError) as raised:
                        finalize(path)
                    self.assertEqual(raised.exception.code, "final-audit-outcome-required")
                    self.assertEqual(path.read_bytes(), before)
                    self.assertFalse(proof_path.exists())
                    self.assertFalse((root / "events.jsonl").exists())

    def test_finalize_run_writes_proof_and_completes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["status"] = "ACCEPTED"
            state["tasks"][0]["attempt"] = 1
            state["tasks"][0]["review"] = {
                "path": "work/WS-01/attempt-1/task-review.json",
                "sha256": "3" * 64,
                "bytes": 10,
            }
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())

            payload = finalize_run(
                state_path,
                operation_id="finalize-op",
                expected_revision=2,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                reason="done",
            )

            self.assertEqual(payload["phase"], "COMPLETE")
            self.assertEqual(payload["nextAction"]["type"], "none")
            proof = json.loads((root / "final/proof.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["schemaVersion"], "agent-run-final-proof.v1")
            self.assertFalse(proof["productionPromotionClaimed"])
            self.assertEqual(proof["operationId"], "finalize-op")
            self.assertEqual(proof["finalAudit"]["path"], "final/final-audit.json")
            self.assertEqual(proof.keys(), FinalizationProof.__required_keys__ | {"operatorSignature"})
            self.assertTrue(proof["operatorSignature"]["signatureVerified"])
            self.assertEqual(
                proof["bodyDigest"],
                canonical_digest({key: value for key, value in proof.items() if key != "bodyDigest"}),
            )

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=3,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof-replay.json",
                    reason="replay",
                )
            self.assertEqual(raised.exception.code, "duplicate-operation")

    # Legacy direct finalization validates malformed reports before an outcome exists.
    def test_missing_or_malformed_final_audit_fields_leave_state_and_proof_unchanged(self) -> None:
        cases = (
            ("completionSignal", None, "completion-signal-required"),
            ("completionSignal", [], "invalid-final-audit"),
            ("findings", {}, "invalid-final-audit"),
            ("productionPromotionClaimed", None, "final-audit-production-claim"),
            ("productionPromotionClaimed", "false", "final-audit-production-claim"),
        )
        for field, value, code in cases:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V3)
                _accept_only_task(state_path)
                before = state_path.read_bytes()
                audit = _final_audit()
                if value is None:
                    audit.pop(field)
                else:
                    audit[field] = value
                write_json_create(root / "final/final-audit.json", audit)
                with self.assertRaises(LifecycleError) as raised:
                    finalize_run(
                        state_path,
                        operation_id="invalid-final-audit-field",
                        expected_revision=1,
                        source_revision="source",
                        final_audit_path="final/final-audit.json",
                        proof_path="final/proof.json",
                        reason="invalid evidence",
                    )
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(state_path.read_bytes(), before)
                self.assertFalse((root / "final/proof.json").exists())
                self.assertFalse((root / "events.jsonl").exists())

    def test_finalize_run_rejects_final_audit_with_open_findings(self) -> None:
        for severity in ("BLOCKER", "CRITICAL", "HIGH", "MEDIUM"):
            with self.subTest(severity=severity), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["tasks"][0]["status"] = "ACCEPTED"
                state["tasks"][0]["attempt"] = 1
                state["tasks"][0]["review"] = {
                    "path": "work/WS-01/attempt-1/task-review.json",
                    "sha256": "3" * 64,
                    "bytes": 10,
                }
                _write_canonical_fixture(state_path, state)
                audit = _final_audit()
                audit["findings"] = [{"id": "F-1", "status": "open", "severity": severity}]
                _apply_accepted_audit(state_path, audit)

                with self.assertRaises(LifecycleError) as raised:
                    finalize_run(
                        state_path,
                        operation_id="finalize-op",
                        expected_revision=2,
                        source_revision="source",
                        final_audit_path="final/final-audit.json",
                        proof_path="final/proof.json",
                        reason="done",
                    )
                self.assertEqual(raised.exception.code, "final-audit-open-findings")

    def test_finalize_run_requires_completion_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V3)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["status"] = "ACCEPTED"
            state["tasks"][0]["attempt"] = 1
            state["tasks"][0]["review"] = {
                "path": "work/WS-01/attempt-1/task-review.json",
                "sha256": "3" * 64,
                "bytes": 10,
            }
            _write_canonical_fixture(state_path, state)
            audit = _final_audit()
            audit.pop("completionSignal")
            write_json_create(root / "final/final-audit.json", audit)

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=1,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "completion-signal-required")

    def test_finalize_run_accepts_explicit_completion_signal_waiver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["status"] = "ACCEPTED"
            state["tasks"][0]["attempt"] = 1
            state["tasks"][0]["review"] = {
                "path": "work/WS-01/attempt-1/task-review.json",
                "sha256": "3" * 64,
                "bytes": 10,
            }
            _write_canonical_fixture(state_path, state)
            audit = _final_audit()
            audit["completionSignal"] = _completion_signal("WAIVED")
            _apply_accepted_audit(state_path, audit)

            payload = finalize_run(
                state_path,
                operation_id="finalize-op",
                expected_revision=2,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                reason="done",
            )

            self.assertEqual(payload["phase"], "COMPLETE")

    def test_finalize_run_records_passing_completion_check_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["completionCheck"] = _completion_check()
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())
            write_json_create(root / "final/completion-check-receipt.json", _completion_check_receipt("PASS"))

            payload = finalize_run(
                state_path,
                operation_id="finalize-op",
                expected_revision=2,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                reason="done",
            )

            self.assertEqual(payload["phase"], "COMPLETE")
            proof = json.loads((root / "final/proof.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["completionCheck"]["receipt"]["path"], "final/completion-check-receipt.json")
            self.assertEqual(proof["completionCheck"]["validation"]["status"], "PASS")
            stored = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["completionCheckReceipt"]["path"], "final/completion-check-receipt.json")

    def test_finalize_run_fails_closed_when_completion_check_receipt_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["completionCheck"] = _completion_check()
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "completion-check-receipt-missing")

    def test_finalize_run_rejects_failed_completion_check_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["completionCheck"] = _completion_check()
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())
            write_json_create(root / "final/completion-check-receipt.json", _completion_check_receipt("FAIL"))

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "completion-check-not-satisfied")

    def test_finalize_run_external_action_check_binds_existing_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            external_identity = {"path": "human/approval.json", "sha256": "a" * 64, "bytes": 100}
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["completionCheck"] = _completion_check(kind="external-action")
            state["externalActionReceipt"] = external_identity
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())
            receipt = _completion_check_receipt("PASS")
            receipt["externalActionReceipt"] = external_identity
            write_json_create(root / "final/completion-check-receipt.json", receipt)

            payload = finalize_run(
                state_path,
                operation_id="finalize-op",
                expected_revision=2,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                reason="done",
            )

            self.assertEqual(payload["phase"], "COMPLETE")
            proof = json.loads((root / "final/proof.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["completionCheck"]["validation"]["checkKind"], "external-action")

    def test_finalize_run_records_current_goal_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            check = _completion_check()
            check_digest = canonical_digest(check)
            state["completionCheck"] = check
            state["completionCheckValidation"] = {
                "schemaVersion": "agent-completion-check-validation.v1",
                "status": "PASS",
                "checkId": check["checkId"],
                "checkKind": check["kind"],
                "receiptPath": check["receiptPath"],
                "requiredEvidenceIds": check["requiredEvidenceIds"],
                "checkDigest": check_digest,
            }
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())
            state = json.loads(state_path.read_bytes())
            write_json_create(root / "final/completion-check-receipt.json", _completion_check_receipt("PASS"))
            write_json_create(root / "final/goal-record.json", _goal_record(state, check_digest=check_digest))

            payload = finalize_run(
                state_path,
                operation_id="finalize-op",
                expected_revision=2,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                goal_record_path="final/goal-record.json",
                reason="done",
            )

            self.assertEqual(payload["phase"], "COMPLETE")
            proof = json.loads((root / "final/proof.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["goalRecord"]["record"]["path"], "final/goal-record.json")
            self.assertEqual(proof["goalRecord"]["validation"]["goalStatus"], "READY_FOR_FINALIZATION")
            self.assertEqual(proof["completionCheck"]["validation"]["checkDigest"], check_digest)
            stored = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["goalRecord"]["path"], "final/goal-record.json")

    def test_finalize_run_rejects_stale_goal_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())
            state = json.loads(state_path.read_bytes())
            record = _goal_record(state)
            record["lineage"]["stateRevision"] = 3
            write_json_create(root / "final/goal-record.json", record)

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    goal_record_path="final/goal-record.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "goal-state-stale")

    def test_finalize_run_rejects_blocking_follow_up_register(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            _apply_accepted_audit(state_path, _final_audit())
            write_json_create(
                root / "final/follow-up-register.json", _follow_up_register(current_scope_impact="completion-proof")
            )

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    follow_up_register_path="final/follow-up-register.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "follow-up-finalization-blocked")

    def test_finalize_run_records_checked_follow_up_register(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            _apply_accepted_audit(state_path, _final_audit())
            write_json_create(root / "final/follow-up-register.json", _follow_up_register(status="SCHEDULED"))

            payload = finalize_run(
                state_path,
                operation_id="finalize-op",
                expected_revision=2,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                follow_up_register_path="final/follow-up-register.json",
                reason="done",
            )

            self.assertEqual(payload["phase"], "COMPLETE")
            proof = json.loads((root / "final/proof.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["followUpRegister"]["register"]["path"], "final/follow-up-register.json")
            self.assertEqual(proof["followUpRegister"]["validation"]["status"], "PASS")

    def test_finalize_run_records_passing_completion_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            final_audit = _final_audit()
            final_audit = _apply_accepted_audit(state_path, final_audit)
            state = json.loads(state_path.read_bytes())
            gate = build_completion_gate_receipt(state=state, final_audit=final_audit)
            write_json_create(root / "final/completion-gate.json", gate)

            payload = finalize_run(
                state_path,
                operation_id="finalize-op",
                expected_revision=2,
                source_revision="source",
                final_audit_path="final/final-audit.json",
                proof_path="final/proof.json",
                completion_gate_receipt_path="final/completion-gate.json",
                reason="done",
            )

            self.assertEqual(payload["phase"], "COMPLETE")
            proof = json.loads((root / "final/proof.json").read_text(encoding="utf-8"))
            self.assertEqual(proof["completionGate"]["validation"]["decision"], "STOP")
            stored = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["completionGateReceipt"]["path"], "final/completion-gate.json")

    def test_finalize_run_rejects_completion_gate_continue_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            final_audit = _final_audit()
            final_audit = _apply_accepted_audit(state_path, final_audit)
            state = json.loads(state_path.read_bytes())
            gate = build_completion_gate_receipt(
                state=state,
                final_audit=final_audit,
                validation_results=[{"id": "VAL-FULL", "status": "FAIL"}],
                required_validation_ids=["VAL-FULL"],
            )
            write_json_create(root / "final/completion-gate.json", gate)

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    completion_gate_receipt_path="final/completion-gate.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "completion-gate-not-ready")

    def test_finalize_run_rejects_final_audit_plan_digest_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V3)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["status"] = "ACCEPTED"
            state["tasks"][0]["attempt"] = 1
            state["tasks"][0]["review"] = {
                "path": "work/WS-01/attempt-1/task-review.json",
                "sha256": "3" * 64,
                "bytes": 10,
            }
            _write_canonical_fixture(state_path, state)
            audit = _final_audit()
            audit["planDigest"] = "9" * 64
            write_json_create(root / "final/final-audit.json", audit)

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=1,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )
            self.assertEqual(raised.exception.code, "final-audit-lineage-mismatch")

    def test_finalize_run_rejects_stale_state_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["status"] = "ACCEPTED"
            state["tasks"][0]["attempt"] = 1
            state["tasks"][0]["review"] = {
                "path": "work/WS-01/attempt-1/task-review.json",
                "sha256": "3" * 64,
                "bytes": 10,
            }
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=3,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )
            self.assertEqual(raised.exception.code, "state-revision-mismatch")

    def test_finalize_run_requires_finalization_gate_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["status"] = "ACCEPTED"
            state["tasks"][0]["attempt"] = 1
            state["tasks"][0]["review"] = {
                "path": "work/WS-01/attempt-1/task-review.json",
                "sha256": "3" * 64,
                "bytes": 10,
            }
            state["tasks"][0]["controllerGates"] = [_gate("G-FINAL", ["finalization"])]
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )
            self.assertEqual(raised.exception.code, "controller-gate-receipt-missing")

    def test_finalize_run_rejects_missing_required_implementation_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            _write_implementation_audit_policy(root, state_path, required=True, final_required=False)
            _apply_accepted_audit(state_path, _final_audit())

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "implementation-audit-required")

    def test_finalize_run_rejects_missing_final_implementation_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _write_state(root, phase="FINAL_AUDIT", schema_version=WORKFLOW_STATE_V7)
            _accept_only_task(state_path)
            _write_implementation_audit_policy(root, state_path, required=True, final_required=True)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"][0]["implementationAuditReport"] = {
                "path": "work/WS-01/attempt-1/implementation-audit.json",
                "sha256": "4" * 64,
                "bytes": 10,
                "taskId": "WS-01",
                "attempt": 1,
                "verdict": "ACCEPTED",
                "reportDigest": "5" * 64,
                "validation": {"status": "PASS", "validationDigest": "6" * 64},
            }
            _write_canonical_fixture(state_path, state)
            _apply_accepted_audit(state_path, _final_audit())

            with self.assertRaises(LifecycleError) as raised:
                finalize_run(
                    state_path,
                    operation_id="finalize-op",
                    expected_revision=2,
                    source_revision="source",
                    final_audit_path="final/final-audit.json",
                    proof_path="final/proof.json",
                    reason="done",
                )

            self.assertEqual(raised.exception.code, "final-implementation-audit-required")


def _prepare_validation_ladder(root: Path, state_path: Path) -> tuple[dict, dict, dict]:
    from tests.workflow.helpers import _bind_managed_git_fixture

    _initialize_managed_git_state(root, state_path)
    _accept_only_task(state_path)
    state = json.loads(state_path.read_bytes())
    manifest_path = root / state["manifestPath"]
    manifest = json.loads(manifest_path.read_bytes())
    command = "python -m unittest discover -s tests -t . -q"
    checks = [{"id": "release-full", "commandDigest": canonical_digest(command)}]
    catalog_body = {"schemaVersion": "agent-validation-check-catalog.v1", "checks": checks}
    catalog = {**catalog_body, "catalogDigest": canonical_digest(catalog_body)}
    manifest["validation"].update(
        commands=[command],
        checkCatalog=catalog,
        validationLadderProfile={"path": "profiles/validation.json", "digest": "1" * 64},
    )
    _bind_managed_git_fixture(root, state, manifest)
    _write_canonical_fixture(state_path, state)
    return state, catalog, json.loads(manifest_path.with_name("plan.lock.json").read_bytes())


def _accept_only_task(state_path: Path) -> None:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["tasks"][0]["status"] = "ACCEPTED"
    state["tasks"][0]["attempt"] = 1
    state["tasks"][0]["review"] = {"path": "work/WS-01/attempt-1/task-review.json", "sha256": "3" * 64, "bytes": 10}
    _write_canonical_fixture(state_path, state)


def _write_implementation_audit_policy(
    root: Path,
    state_path: Path,
    *,
    required: bool,
    final_required: bool,
) -> None:
    manifest_path = root / "plans/package/plan.manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "status": "FROZEN",
                "planRevision": 1,
                "package": {"id": "package"},
                "implementationAudit": {"required": required, "finalRequired": final_required},
            }
        ),
        encoding="utf-8",
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["manifestPath"] = "plans/package/plan.manifest.json"
    _write_canonical_fixture(state_path, state)


def _completion_check(*, kind: str = "verification") -> dict:
    return {
        "schemaVersion": "agent-completion-check.v1",
        "checkId": "done-check",
        "kind": kind,
        "description": "Observable completion evidence for the requested outcome.",
        "receiptPath": "final/completion-check-receipt.json",
        "requiredEvidenceIds": ["EV-FINAL"],
    }


def _completion_check_receipt(status: str) -> dict:
    return {
        "schemaVersion": "agent-completion-check-receipt.v1",
        "checkId": "done-check",
        "runId": "run",
        "packageId": "package",
        "planRevision": 1,
        "planDigest": "0" * 64,
        "sourceRevision": "source",
        "status": status,
        "evidenceIds": ["EV-FINAL"],
        "verifier": {"id": "observable-check"},
        "checkedAt": "2026-07-30T08:00:00Z",
    }


def _goal_record(state: dict, *, check_digest: str | None = None) -> dict:
    record = {
        "schemaVersion": "agent-goal-record.v1",
        "goalId": "release-015",
        "userIntent": "Finish the requested release with validation.",
        "ownerOutcome": "Final proof links accepted work, completion evidence and continuity context.",
        "constraints": ["Do not commit work/", "Fail closed on stale state"],
        "status": "READY_FOR_FINALIZATION",
        "lineage": {
            "runId": state["runId"],
            "packageId": state["packageId"],
            "planRevision": state["planRevision"],
            "planDigest": state["planDigest"],
            "sourceRevision": state["sourceRevision"],
            "stateRevision": state["stateRevision"],
        },
        "evidenceIds": ["EV-FINAL"],
        "updatedAt": "2026-07-30T08:00:00Z",
    }
    if check_digest is not None:
        record["completionCheck"] = {"checkId": "done-check", "checkDigest": check_digest}
    return record


def _follow_up_register(*, status: str = "SCHEDULED", current_scope_impact: str = "none") -> dict:
    item = {
        "id": "FU-01",
        "title": "Deferred documentation polish",
        "owner": {"id": "release-lead"},
        "status": status,
        "source": {
            "requirementIds": ["R-1"],
            "acceptanceIds": ["AC-1"],
            "outOfScopeReason": "Outside current release boundary.",
        },
        "targetRelease": "next",
        "currentScopeImpact": current_scope_impact,
        "closureEvidence": {"requiredEvidenceIds": ["EV-FOLLOWUP"], "requiredArtifacts": []},
        "reason": "scheduled outside current scope",
    }
    if status == "CLOSED":
        item["closure"] = {
            "status": "PASS",
            "evidenceIds": ["EV-FOLLOWUP"],
            "artifacts": [],
            "verifier": {"id": "reviewer"},
            "reason": "closed",
            "closedAt": "2026-07-30T09:30:00Z",
        }
    return {
        "schemaVersion": "agent-follow-up-register.v1",
        "lineage": {
            "runId": "run",
            "packageId": "package",
            "planRevision": 1,
            "planDigest": "0" * 64,
            "sourceRevision": "source",
        },
        "items": [item],
        "updatedAt": "2026-07-30T09:30:00Z",
    }


if __name__ == "__main__":
    unittest.main()
