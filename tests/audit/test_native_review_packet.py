"""Exercise real freeze candidates with synthetic, non-authoritative review evidence."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.audit.review_packet import ReviewPacketRequest, prepare_review_packet, read_review_artifact
from agent_lifecycle.cli.plan_lock_commands import prepare_freeze_candidate
from agent_lifecycle.contracts import canonical_digest, sha256_hex
from agent_lifecycle.planning import validate_plan_manifest
from agent_lifecycle.review.validation import derive_delta_selection
from tests.cli.test_artifact_authoring_commands import _write_draft
from tests.review import review_for, subject_for, write_json
from tests.workflow.test_transaction_projection import _git


class NativeReviewPacketTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = self.root = Path(temporary.name).resolve()
        _git(root, "init", "-q")
        for name in ("runtime.py", "authority.txt", "fix.txt"):
            (root / name).write_bytes(b"example\n")
        _git(root, "add", ".")
        _git(
            root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        )
        (root / ".git/info").mkdir(exist_ok=True)
        (root / ".git/info/exclude").write_bytes(b"/plan/\n/candidates/\n")
        _, self.draft = _write_draft(root)
        self.draft["baseRevision"] = {"sha": _git(root, "rev-parse", "HEAD")}
        self.draft["workstreams"][0].update(owner="worker", acceptanceIds=["AC-01"])

    def candidate(self, revision: int) -> str:
        self.draft["planRevision"] = revision
        self.draft["specification"]["requirements"][0]["description"] = f"requirement {revision}"
        path = "plan/plan.manifest.json"
        write_json(self.root, path, self.draft)
        receipt = prepare_freeze_candidate(
            manifest_path=path, output_path=f"candidates/r{revision}", repository_root=self.root
        )
        name = receipt["candidateManifest"]
        doc = json.loads((self.root / name).read_bytes())
        self.assertEqual(validate_plan_manifest(doc, require_completeness=True)["status"], "FROZEN")
        return name

    def test_native_full_then_delta_and_historical_byte_drift(self) -> None:
        first = self.candidate(1)
        output = "candidates/r1.review-subject.json"
        full = prepare_review_packet(self.root, ReviewPacketRequest(manifest=first, subject_out=output))
        self.assertEqual(full["mode"], "FULL")
        subject = json.loads((self.root / output).read_bytes())
        raw = (self.root / first).read_bytes()
        self.assertEqual(subject["manifest"], json.loads(raw))
        self.assertEqual(subject["fileDigests"][first], sha256_hex(raw))
        self.assertEqual(full["candidateHash"], canonical_digest(subject["manifest"]))
        baseline = subject["manifest"]["planReview"]["report"]
        write_json(self.root, baseline, review_for(self.root, subject, "native-full"))
        second = self.candidate(2)
        request = ReviewPacketRequest(manifest=second, baseline=baseline)
        delta = prepare_review_packet(self.root, request)
        self.assertEqual(delta["mode"], "DELTA_ELIGIBLE")
        self.assertEqual(delta["baseHash"], full["candidateHash"])
        self.assertIn("requirement:REQ-01", delta["changedNodes"])
        for packet in (full, delta):
            self.assertTrue(packet["admissionRequired"])
            self.assertTrue(packet["readOnly"])
            self.assertFalse(packet["modelCallsStarted"])
        (self.root / first).write_bytes(raw + b" ")
        self.assertEqual(prepare_review_packet(self.root, request)["mode"], "FULL_REQUIRED")

    def test_candidate_drift_during_inventory_writes_nothing(self) -> None:
        first = self.candidate(1)
        out = "candidates/r1.review-subject.json"

        def read(root: Path, path: str) -> bytes:
            raw = read_review_artifact(root, path)
            if path == first:
                (root / path).write_bytes(raw + b" ")
            return raw

        with patch("agent_lifecycle.audit.review_packet.read_review_artifact", side_effect=read):
            packet = prepare_review_packet(self.root, ReviewPacketRequest(manifest=first, subject_out=out))
        self.assertEqual(packet["mode"], "FULL_REQUIRED")
        self.assertFalse((self.root / out).exists())

    def test_native_contract_required(self) -> None:
        first = self.candidate(1)
        doc = json.loads((self.root / first).read_bytes())
        output = "candidates/refused.review-subject.json"
        request = ReviewPacketRequest(manifest=first, subject_out=output)
        for change in (
            {"unknownField": True},
            {"status": []},
            {"packageIntegrity": {"lockSchemaVersion": {}}},
            {"packageIntegrity": {"inventorySource": []}},
            {"packageIntegrity": {"undeclaredTopLevelFiles": {}}},
            {"extensions": {"securityAnalysis": {"activation": []}}},
        ):
            with self.subTest(change=change):
                write_json(self.root, first, {**doc, **change})
                result = prepare_review_packet(self.root, request)
                self.assertEqual(result["mode"], "FULL_REQUIRED")
                self.assertEqual(result["reasons"], ["plan-manifest-contract-failed"])
                self.assertFalse((self.root / output).exists())

    def test_changed_native_package_requires_full_review(self) -> None:
        first = self.candidate(1)
        original = json.loads((self.root / first).read_bytes())
        self.draft["package"]["id"] = "different-package"
        second = self.candidate(2)
        successor = json.loads((self.root / second).read_bytes())
        result = derive_delta_selection(subject_for(self.root, original), subject_for(self.root, successor))
        self.assertEqual(result["mode"], "FULL_REQUIRED")
        self.assertIn("PACKAGE_MISMATCH", result["reasons"])

    def test_cross_schema_requires_full_review(self) -> None:
        first = self.candidate(1)
        second = self.candidate(2)
        legacy = json.loads((self.root / first).read_bytes())
        legacy["schemaVersion"] = "agent-plan.v1"
        write_json(self.root, first, legacy)
        native = json.loads((self.root / second).read_bytes())
        result = derive_delta_selection(subject_for(self.root, legacy), subject_for(self.root, native))
        self.assertEqual(result["mode"], "FULL_REQUIRED")
        self.assertIn("MANIFEST_SCHEMA_CHANGED", result["reasons"])
