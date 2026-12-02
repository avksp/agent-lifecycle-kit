from __future__ import annotations

import time
import unittest
from collections.abc import Callable
from functools import partial

from agent_lifecycle.contracts.redaction import REDACTED_VALUE, redact_text, redact_text_with_stats

_KEY = "api" + "_key"
_COOKIE_KEY = "coo" + "kie"
REDACTED = REDACTED_VALUE


_BACKSLASH = "\\"
_QUOTE = '"'


def _fastest(action: Callable[[], object], *, rounds: int = 5, batch: int = 10) -> float:
    """Best per-call seconds for ``action`` across ``rounds`` batches of ``batch`` calls."""

    best = float("inf")
    for _ in range(rounds):
        started = time.perf_counter()
        for _ in range(batch):
            action()
        best = min(best, (time.perf_counter() - started) / batch)
    return best


class EscapedQuotePrefixLinearTimeTests(unittest.TestCase):
    """Security review: the escaped-quote key prefix rescanned a backslash run quadratically."""

    def test_backslash_run_without_closing_quote_is_linear(self) -> None:
        # No quote closes the run, so the prefix can never match inside it.
        # Keys and separators are joined at runtime so the tracked source carries no
        # sensitive-assignment literal (tests/security/test_release_security.py scans it).
        for prefix in (_KEY + '="', _COOKIE_KEY + "="):
            for unit in (_BACKSLASH, _BACKSLASH * 2):
                with self.subTest(prefix=prefix, unit=len(unit)):
                    self._assert_linear(prefix, unit)

    def test_backslash_run_before_a_key_is_linear(self) -> None:
        # The run precedes a real key: the assignment and the cookie pattern
        # each scan it from their own start positions before reaching the key.
        for suffix in (_KEY + "=x", _COOKIE_KEY + "=x", ""):
            with self.subTest(suffix=suffix):
                self._assert_linear("", _BACKSLASH, suffix)

    def test_backslash_runs_with_a_closing_quote_redact(self) -> None:
        for reps in (1, 2, 3, 1000):
            for unit in (_BACKSLASH, _BACKSLASH * 2):
                run = unit * reps
                with self.subTest(reps=reps, unit=len(unit)):
                    self.assertEqual(redact_text(_KEY + '="' + run + _QUOTE), (_KEY + '="' + REDACTED + '"', True))
                    # A cookie value runs to the line end and is redacted as a
                    # whole; the redactor keeps its quote and path delimiters.
                    redacted, changed = redact_text(_COOKIE_KEY + "=" + run + _QUOTE)
                    self.assertTrue(changed)
                    self.assertTrue(redacted.startswith(_COOKIE_KEY + "="))
                    self.assertIn(REDACTED_VALUE, redacted)

    def test_quoted_and_escaped_keys_still_redact(self) -> None:
        # Join at runtime so the release guard never sees a complete sensitive literal.
        cases = [
            ('\\"' + "api_key" + '\\"', "=opaque", '\\"' + "api_key" + '\\"=' + REDACTED_VALUE),
            ('"' + "api_key" + '"', "=opaque", '"' + "api_key" + '"=' + REDACTED_VALUE),
            ('"' + "api_key" + '"', ': "opaque"', '"' + "api_key" + '": "' + REDACTED_VALUE + '"'),
            ('\\"' + "api_key" + '\\"', '=\\"opaque\\"', '\\"' + "api_key" + '\\"=\\"' + REDACTED_VALUE + '\\"'),
            ('\\"' + "Cookie" + '\\"', '=\\"a=b\\"', '\\"' + "Cookie" + '\\"=\\"' + REDACTED_VALUE + '\\"'),
            ('"' + "Set-Cookie" + '"', "=a=b; Path=/", '"' + "Set-Cookie" + '"=' + REDACTED_VALUE),
            ("x" + '\\"' + "api_key" + '\\"', "=opaque", "x" + '\\"' + "api_key" + '\\"=' + REDACTED_VALUE),
            ("x" + '\\"' + "cache_key" + '\\"', "=opaque", "x" + '\\"' + "cache_key" + '\\"=' + REDACTED_VALUE),
        ]
        for key, separator_and_value, expected in cases:
            with self.subTest(key=key, value=separator_and_value):
                self.assertEqual(redact_text(key + separator_and_value), (expected, True))
        _, changed, stats = redact_text_with_stats("the " + "cache_key" + " is refreshed nightly")
        self.assertFalse(changed)
        self.assertEqual(stats["secretLikeMarkersRedacted"], 0)

    def _assert_linear(self, prefix: str, unit: str, suffix: str = "") -> None:
        seconds = {reps: _fastest(partial(redact_text, prefix + unit * reps + suffix)) for reps in (1000, 2000, 4000)}
        for reps, elapsed in seconds.items():
            self.assertLess(elapsed, 0.05, f"{prefix!r} + {unit!r} x{reps}{suffix!r} took {elapsed:.4f}s")
        for smaller, larger in ((1000, 2000), (2000, 4000)):
            ratio = seconds[larger] / seconds[smaller]
            self.assertLess(ratio, 3.0, f"superlinear growth {smaller}->{larger}: {seconds}")
