"""Exercise the review-packet application boundary without CLI ownership."""

from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from io import StringIO
from pathlib import Path

from agent_lifecycle.audit.review_packet import prepare_review_packet
from agent_lifecycle.cli import main
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.review_input_types import ReviewPacketRequest
from tests.review import synthetic_case, synthetic_full_case, write_json


class ReviewPacketServiceTests(unittest.TestCase):
    def test_legacy_and_unbound_baselines_refuse_without_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = synthetic_case(root, git_repository=True, negative=False)
            legacy = {**case["baseline"], "schemaVersion": "agent-plan-review.v1"}
            for field in ("reviewAuthority", "subject", "reviewScope"):
                legacy.pop(field)
            for report, reason in (
                (legacy, "review-scope-unavailable"),
                ({"status": "PASS"}, "review-baseline-verdict-unavailable"),
                ({"verdict": "ACCEPTED", "reviewer": {"independent": True}}, "review-baseline-verdict-unavailable"),
                ({**legacy, "advisory": True}, "review-baseline-verdict-unavailable"),
                ({**case["baseline"], "advisoryOnly": True}, "review-baseline-verdict-unavailable"),
                ({"schemaVersion": "agent-plan-review.v1", "advisory": True}, "review-baseline-verdict-unavailable"),
            ):
                with self.subTest(reason=reason):
                    write_json(root, "plans/r1/review.json", report)
                    request = ReviewPacketRequest(
                        manifest="plans/r2/plan.manifest.json", baseline="plans/r1/review.json"
                    )
                    packet = prepare_review_packet(root, request)
                    self.assertEqual(packet["reasons"], [reason])
                    self.assertEqual(packet["input"], "baseline")
                    self.assertEqual(packet["nextAction"], "SUPPLY_BOUND_FULL_REVIEW")
                    self.assertFalse(packet["modelCallsStarted"])
                    self.assertEqual(packet["mode"], "FULL_REQUIRED")

    def test_full_baseline_with_invalid_closures_requires_full_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = synthetic_case(root, git_repository=True, negative=False)
            request = ReviewPacketRequest(
                manifest="plans/r2/plan.manifest.json",
                baseline="plans/r1/review.json",
                subject_out="next.review-subject.json",
            )
            for closures in (None, [{}]):
                with self.subTest(closures=closures):
                    write_json(root, "plans/r1/review.json", {**case["baseline"], "findingClosures": closures})
                    packet = prepare_review_packet(root, request)
                    self.assertEqual(packet["mode"], "FULL_REQUIRED")
                    self.assertEqual(packet["reasons"], ["review-closure-invalid"])
                    self.assertFalse(packet["modelCallsStarted"])
                    self.assertFalse((root / "next.review-subject.json").exists())

    def test_candidate_refusal_distinguishes_links_from_inventory_and_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = synthetic_full_case(root)["manifest"]
            path = "plans/r1/plan.manifest.json"
            request = ReviewPacketRequest(
                manifest=path, out="x.review-packet.json", subject_out="x.review-subject.json"
            )
            for change, action in (
                ({"schemaVersion": "unknown"}, "CHECK_MANIFEST_SCHEMA_AND_STATUS"),
                ({"planFiles": [*manifest["planFiles"], "plans/r1/missing.md"]}, "RESTORE_INVENTORY"),
                ({"acceptance": {"criteria": [{"id": "A1", "evidenceIds": ["E1"]}]}}, "REPAIR_REQUIREMENT_LINKS"),
            ):
                with self.subTest(action=action):
                    write_json(root, path, {**manifest, **change})
                    packet = prepare_review_packet(root, request)
                    self.assertEqual(packet["mode"], "FULL_REQUIRED")
                    self.assertEqual(packet["input"], "candidate")
                    self.assertEqual(packet["nextAction"], action)
                    self.assertTrue(packet["readOnly"])
                    self.assertFalse(packet["modelCallsStarted"])
                    digest = packet.pop("packetDigest")
                    self.assertEqual(digest, canonical_digest(packet))
                    self.assertFalse((root / request.out).exists())
                    self.assertFalse((root / request.subject_out).exists())

    def test_service_and_cli_have_identical_packets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            synthetic_case(root, git_repository=True)
            request = ReviewPacketRequest(
                manifest="plans/r2/plan.manifest.json",
                baseline="plans/r1/review.json",
            )
            packet = prepare_review_packet(root, request)
            stdout = StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(
                    [
                        "plan",
                        "review-packet",
                        "--repository-root",
                        str(root),
                        "--manifest",
                        request.manifest,
                        "--baseline",
                        request.baseline,
                    ]
                )
            self.assertEqual(code, 0)
            self.assertEqual(packet, json.loads(stdout.getvalue()))
            self.assertEqual(packet["mode"], "DELTA_ELIGIBLE")
            self.assertFalse(packet["modelCallsStarted"])

    def test_source_drift_refuses_both_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            synthetic_case(root, git_repository=True)
            (root / "runtime.py").write_text("unreviewed change")
            request = ReviewPacketRequest(
                manifest="plans/r2/plan.manifest.json",
                baseline="plans/r1/review.json",
                out="packet.review-packet.json",
                subject_out="packet.review-subject.json",
            )
            result = prepare_review_packet(root, request)
            self.assertEqual(result["mode"], "FULL_REQUIRED")
            self.assertIn("review-runtime-changed", result["reasons"])
            self.assertFalse(result["modelCallsStarted"])
            self.assertFalse((root / request.out).exists())
            self.assertFalse((root / request.subject_out).exists())

    def test_service_publishes_only_advisory_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = synthetic_case(root, git_repository=True)
            request = ReviewPacketRequest(
                manifest="plans/r2/plan.manifest.json",
                baseline="plans/r1/review.json",
                out="packet.review-packet.json",
                subject_out="packet.review-subject.json",
            )
            packet = prepare_review_packet(root, request)
            self.assertEqual(json.loads((root / request.out).read_bytes()), packet)
            self.assertEqual(json.loads((root / request.subject_out).read_bytes()), case["delta"]["subject"])
            self.assertFalse((root / "plans/r2/plan.lock.json").exists())

    def test_invalid_limit_is_rejected_before_reading_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(LifecycleError) as raised:
                prepare_review_packet(Path(directory), ReviewPacketRequest(manifest="missing.json", max_bytes=1023))
            self.assertEqual(raised.exception.code, "review-packet-limit")

    def test_missing_input_refuses_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = prepare_review_packet(
                root, ReviewPacketRequest(manifest="missing.json", out="x.review-packet.json")
            )
            self.assertEqual(result["mode"], "FULL_REQUIRED")
            self.assertFalse(result["modelCallsStarted"])
            self.assertEqual(list(root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
