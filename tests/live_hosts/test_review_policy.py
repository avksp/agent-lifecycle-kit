import tempfile
import unittest
from pathlib import Path

from tools.live_hosts.review_mesh_runner import Route
from tools.live_hosts.review_policy import choose_review

from agent_lifecycle.contracts import LifecycleError


class ReviewPolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / ".alk/config.toml"
        self.config.parent.mkdir()
        self.author = Route("devin", "model-a", "high", True)
        self.reviewer = Route("devin", "model-b", "high", True)

    def choose(self, body, available=True, reviewer=None):
        self.config.write_text("[budgets]\nmax_tokens=12\n[review]\n" + body, encoding="utf-8")
        return choose_review(self.root, self.author, reviewer or self.reviewer, ars_available=available)

    def test_engine(self):
        self.assertEqual(self.choose("")["skill"], "ars-review-implementation")
        self.assertEqual(self.choose("", False)["skill"], "alk-verify")
        self.assertEqual(self.choose('engine="builtin"')["skill"], "alk-verify")
        self.assertEqual(self.choose('engine="ars"')["skill"], "ars-review-implementation")
        with self.assertRaises(LifecycleError):
            self.choose('engine="ars"', False)

    def test_closed_keys_and_independence(self):
        for body in ('engine="other"', "cross_review=1", 'command="anything"', "engine=[", "engine=[]"):
            with self.subTest(body=body), self.assertRaises(LifecycleError):
                self.choose(body)
        strict = 'cross_review="different_host"'
        other = self.reviewer._replace(host="other-host")
        self.assertNotEqual(self.choose(strict, reviewer=other), self.choose("", reviewer=other))
        for body, candidate in (
            (strict, self.reviewer),
            (strict, other._replace(model=self.author.model)),
            ("", self.author._replace(effort="max")),
            ("", self.reviewer._replace(live=False)),
        ):
            with self.subTest(route=candidate), self.assertRaises(LifecycleError):
                self.choose(body, reviewer=candidate)

    def test_stricter_mesh_policy(self):
        from unittest.mock import Mock

        from tools.live_hosts.review_policy import ReviewEngines

        engines = ReviewEngines(author=self.author, builtin=Mock())
        self.choose("")
        model = dict(required=True, requiredDimensions=["model"])
        both = dict(required=True, requiredDimensions=["host", "model"])
        self.assertIs(engines.select(self.root, self.reviewer, model)[0], engines.builtin)
        with self.assertRaises(LifecycleError):
            engines.select(self.root, self.reviewer, both)
        self.assertIs(engines.select(self.root, self.reviewer._replace(host="other"), both)[0], engines.builtin)
