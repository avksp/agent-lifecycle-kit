import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from tools.live_hosts.review_mesh_runner import Route
from tools.live_hosts.review_policy import ReviewEngines, ReviewProcedure, choose_review

from agent_lifecycle.contracts import LifecycleError, canonical_bytes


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
        engines = ReviewEngines(author=self.author, builtin=self.procedure("alk-verify"))
        self.choose("")
        model = dict(required=True, requiredDimensions=["model"])
        both = dict(required=True, requiredDimensions=["host", "model"])
        self.assertIs(engines.select(self.root, self.reviewer, model)[0], engines.builtin)
        with self.assertRaises(LifecycleError):
            engines.select(self.root, self.reviewer, both)
        self.assertIs(engines.select(self.root, self.reviewer._replace(host="other"), both)[0], engines.builtin)

    def procedure(self, name):
        plugin = Path(self.enterContext(tempfile.TemporaryDirectory()))
        skill = plugin / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\nReview")
        if name == "ars-review-implementation":
            (skill / "references").mkdir()
            (skill / "references/boundary.md").write_text("Boundary")
        return ReviewProcedure.load(plugin, name, Mock())

    def test_only_qualified_procedure_matches(self):
        builtin = self.procedure("alk-verify")
        ars = self.procedure("ars-review-implementation")
        self.choose("")
        policy = dict(required=False)
        for bad in (Mock(), builtin):
            engines = ReviewEngines(author=self.author, builtin=builtin, ars=bad)
            with self.assertRaises(LifecycleError):
                engines.select(self.root, self.reviewer, policy)
        engines = ReviewEngines(author=self.author, builtin=builtin, ars=ars)
        selected, pin = engines.select(self.root, self.reviewer, policy)
        self.assertIs(selected, ars)
        self.assertEqual(pin["procedureDigest"], ars.digest())
        boundary = ars.root / "skills/ars-review-implementation/references/boundary.md"
        boundary.write_text("Changed")
        with self.assertRaises(LifecycleError):
            engines.select(self.root, self.reviewer, policy)
        boundary.unlink()
        with self.assertRaises(LifecycleError):
            ReviewProcedure.load(ars.root, ars.files.name, Mock())

    def test_invalid_installation(self):
        plugin = Path(self.enterContext(tempfile.TemporaryDirectory()))
        skill = plugin / "skills/alk-verify/SKILL.md"
        skill.parent.mkdir(parents=True)
        for body in (
            b"---\nname: alk-verify\n---\n",
            b"",
            b"---\nname: other\n---\nReview",
            b"x" * 65537,
            b"---\nname: alk-verify\n---\n\xff",
        ):
            skill.write_bytes(body)
            with self.assertRaises(LifecycleError):
                ReviewProcedure.load(plugin, "alk-verify", Mock())

    def test_project_cannot_supply_the_procedure(self):
        plugin = self.procedure("alk-verify")
        self.root = plugin.root
        self.config = self.root / ".alk/config.toml"
        self.config.parent.mkdir()
        self.choose("")
        engines = ReviewEngines(author=self.author, builtin=plugin)
        with self.assertRaises(LifecycleError):
            engines.select(self.root, self.reviewer, dict(required=False))

    def test_opencode_private_profile(self):
        from tools.live_hosts.opencode_review import procedure_profile

        for name in ("alk-verify", "ars-review-implementation"):
            with self.subTest(name=name):
                files = self.procedure(name).files
                profile = procedure_profile(files)
                self.assertEqual(set(profile), {"agent", "permission"})
                self.assertEqual(profile["permission"], {"*": "deny"})
                self.assertEqual(list(profile["agent"]), ["alk-reviewer"])
                agent = profile["agent"]["alk-reviewer"]
                self.assertEqual(agent["permission"], {"*": "deny"})
                self.assertEqual(agent["mode"], "primary")
                expected = files.skill + (b"\n\nBoundary" if name == "ars-review-implementation" else b"")
                self.assertEqual(agent["prompt"].encode(), expected)

    def test_devin_system_delivery(self):
        for name in ("alk-verify", "ars-review-implementation"):
            files = self.procedure(name).files
            body = files.instructions().decode()
            self.assertEqual(files.devin_rule(), b"---\ntrigger: always_on\n---\n" + body.encode())
            system = dict(source="system", message="Rule\n" + body)
            user = dict(source="user", message=body)
            agent = dict(source="agent", message=body)
            files.require_devin_delivery(canonical_bytes(dict(steps=[system, user, agent])))
            for invalid in (
                [user, agent],
                [user, system],
                [system, user, system],
                [system, system, user],
                [dict(system, message=body[:-1]), user],
                [system],
                [None],
            ):
                with self.subTest(name=name, steps=invalid), self.assertRaises(LifecycleError):
                    files.require_devin_delivery(canonical_bytes(dict(steps=invalid)))
