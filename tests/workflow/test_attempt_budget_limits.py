"""Boundary cases for attempt conformance, independent of permission to start work."""

import unittest

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow.attempt_budget_limits import (
    AttemptLimits,
    evaluate_attempt_limits,
    validate_attempt_limits,
)

LIMITS = dict(maxBillableTokens=120000, maxInvocations=5, maxWallSeconds=120, maxReworkRounds=1)
USAGE = dict(billableTokens=120000, invocations=5, wallSeconds=120)


def measure(usage=USAGE, *, limits=LIMITS, rounds=1, wall=120, calls=None):
    return evaluate_attempt_limits(
        limits, usage, rework_rounds=rounds, elapsed_wall_seconds=wall, local_invocations=calls
    )


class AttemptBudgetLimitTests(unittest.TestCase):
    def test_consecutive_proposals_preserve_prior_values(self):
        original = dict(maxBillableTokens=1000, maxInvocations=2, maxWallSeconds=120, maxReworkRounds=1)
        changes = dict(maxBillableTokens=1050, maxInvocations=4)
        initial = AttemptLimits.from_dict(original)
        first = initial.amended(changes, wall_ceiling=120, rework_ceiling=2)
        second = first.amended({"maxBillableTokens": 1100}, wall_ceiling=120, rework_ceiling=2)
        original.clear()
        changes.clear()
        self.assertEqual(initial, (1000, 2, 120, 1))
        self.assertEqual(first, (1050, 4, 120, 1))
        self.assertEqual(second._asdict(), dict(LIMITS, maxBillableTokens=1100, maxInvocations=4))

    def test_partial_changes_are_absolute(self):
        for cap in (120000, 240000):
            delta = {"maxBillableTokens": cap}
            validate_attempt_limits(delta, partial=True)
            with self.assertRaises(LifecycleError):
                validate_attempt_limits(delta)
            limits = {**LIMITS, **delta}
            for tokens, expected in ((cap, "PASS"), (cap + 1, "FAIL")):
                with self.subTest(cap=cap, tokens=tokens):
                    result = measure({**USAGE, "billableTokens": tokens}, limits=limits)
                    self.assertEqual(result["status"], expected)
                    self.assertEqual([item["limit"] for item in result["checks"]], [cap, 5, 120, 1])

    def test_cap_types_and_ranges(self):
        validate_attempt_limits({**LIMITS, "maxReworkRounds": 0, "maxWallSeconds": 2**63 - 1})
        for bad in (
            {},
            {"unknown": 1},
            {"maxReworkRounds": -1},
            {"maxInvocations": 0},
            {"maxBillableTokens": True},
            {"maxWallSeconds": 2**63},
        ):
            with self.subTest(bad=bad), self.assertRaises(LifecycleError) as error:
                validate_attempt_limits(bad, partial=True)
            self.assertEqual(error.exception.code, "invalid-cap-deltas")

    def test_local_and_provider_counts_do_not_add(self):
        self.assertEqual(measure(calls=5)["status"], "PASS")
        for report in (
            measure(calls=6),
            measure(wall=121),
            measure(rounds=2),
            measure({**USAGE, "wallSeconds": 121}),
            measure({**USAGE, "invocations": 6}, calls=1),
        ):
            self.assertEqual(report["status"], "FAIL")

    def test_missing_counters_never_hide_known_overruns(self):
        report = measure({})
        self.assertEqual(report["status"], "UNAVAILABLE")
        self.assertEqual(report["missingProviderMetrics"], ["billableTokens", "invocations", "wallSeconds"])
        self.assertEqual([check["value"] for check in report["checks"]], [None, None, 120, 1])
        self.assertEqual(measure({}, calls=5)["checks"][1]["status"], "UNAVAILABLE")
        for result in (
            measure({}, calls=6),
            measure({}, wall=121),
            measure({}, rounds=2),
            measure({"billableTokens": 120001}),
        ):
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(result["missingProviderMetrics"])

    def test_invalid_measurements_are_not_missing(self):
        for value in (-1, True, "4", 1.5, 2**63):
            with self.subTest(value=value), self.assertRaises(LifecycleError):
                measure({"invocations": value})
        for args in ({"wall": None}, {"rounds": False}, {"calls": -1}):
            with self.subTest(args=args), self.assertRaises(LifecycleError):
                measure({}, **args)
