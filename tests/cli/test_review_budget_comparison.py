from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.cli.plan_lock_commands import inspect_review_budget_amendment
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.planning.preparation_budget import evaluate_preparation_budget
from tests.cli.test_plan_review_admission import ReviewAdmissionFixture


class ReviewBudgetComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        f = self.fixture = ReviewAdmissionFixture(root)
        f.snapshot["ceilingTokens"] = 99
        f.write_budget(f.snapshot)
        self.digest = f.preflight()[1]["receiptDigest"]

    def inspect(self, ceiling=100):
        f = self.fixture
        before = f.inventory()
        try:
            return inspect_review_budget_amendment(
                repository_root=f.root,
                manifest_path=f.manifest,
                preparation_path=f.preparation,
                packet_path="packet.txt",
                request_path="request.json",
                expected_preflight_digest=self.digest,
                proposed_ceiling=ceiling,
            )
        finally:
            self.assertEqual(f.inventory(), before)

    def test_comparison_preserves_reserves_and_cannot_authorize(self):
        with patch(
            "agent_lifecycle.cli.plan_lock_commands.evaluate_preparation_budget", wraps=evaluate_preparation_budget
        ) as evaluate:
            result = self.inspect()
        original, proposed = evaluate.call_args_list
        self.assertEqual(original.kwargs, proposed.kwargs)
        self.assertEqual(original.args[0], self.fixture.snapshot)
        self.assertEqual(proposed.args[0], dict(self.fixture.snapshot, ceilingTokens=100))
        self.assertEqual(result["status"], "DATA_CANDIDATE")
        self.assertEqual(result["preflightDigest"], self.digest)
        self.assertEqual(result["previousDecision"]["status"], "DEFERRED")
        self.assertEqual(result["proposedDecision"]["status"], "READY")
        self.assertEqual(result["proposedDecision"]["upperBoundTokens"], 100)
        self.assertEqual(result["proposedDecision"]["lowerBoundTokens"], 90)
        self.assertEqual(self.inspect(89)["proposedDecision"]["status"], "INSUFFICIENT")
        for key in ("authorityClaimed", "modelCallsStarted", "financialAdmission", "nativePermissionGranted"):
            self.assertIs(result[key], False)

    def test_unknown_is_preserved_and_reserve_changes_invalidate_basis(self):
        f = self.fixture
        f.snapshot["startedAbsentFromGross"] = [{"operationId": "subscription", "unreportedTokens": None}]
        f.write_budget(f.snapshot)
        with self.assertRaises(LifecycleError):
            self.inspect()
        self.digest = f.preflight()[1]["receiptDigest"]
        decision = self.inspect()["proposedDecision"]
        self.assertIsNone(decision["upperBoundTokens"])
        self.assertEqual(decision["reasonCode"], "BUDGET_USAGE_UNAVAILABLE")
        f.snapshot["reserves"][0]["operationId"] = "replacement"
        f.write_budget(f.snapshot)
        with self.assertRaises(LifecycleError):
            self.inspect()

    def test_bad_original_or_proposal_cannot_be_repaired(self):
        for value in (99, True, None, -1, 2**63):
            with self.subTest(value=value), self.assertRaises(LifecycleError):
                self.inspect(value)
        f = self.fixture
        f.write_budget(dict(f.snapshot, ceilingTokens=False))
        self.digest = f.preflight()[1]["receiptDigest"]
        with self.assertRaises(LifecycleError):
            self.inspect()

    def test_existing_lock_or_review_closes_comparison(self):
        f = self.fixture
        lock = (f.root / f.manifest).with_name("plan.lock.json")
        lock.write_text("{}")
        with self.assertRaises(LifecycleError):
            self.inspect()
        lock.unlink()
        f.write_review()
        with self.assertRaises(LifecycleError):
            self.inspect()

    def test_insufficient_ceiling_cannot_hide_invalid_cold_cache_bound(self):
        f = self.fixture
        for old in (99, 88):
            for bound in (
                None,
                dict(f.snapshot["coldCacheBound"], tokens=False),
                dict(f.snapshot["coldCacheBound"], commandDigest="0" * 64),
            ):
                with self.subTest(old=old, bound=bound):
                    f.write_budget(dict(f.snapshot, ceilingTokens=old, coldCacheBound=bound))
                    self.digest = f.preflight()[1]["receiptDigest"]
                    with self.assertRaises(LifecycleError):
                        self.inspect(89)
