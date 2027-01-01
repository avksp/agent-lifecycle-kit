"""Profile-specific skill sets must agree with both the package and its report."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.agent_plugin_qualification_schemas import validate_qualification_profile
from agent_lifecycle.host_protocol.agent_plugin_qualification import (
    build_offline_qualification_receipt,
    run_agent_plugin_qualification_probe,
)
from tests.host_protocol.test_agent_plugin_qualification import _profile

LEGACY = [
    "agent-first-planning",
    "agent-plan-to-workers",
    "agent-workflow-orchestrator",
    "audit-agent-plan",
    "audit-plan-implementation",
    "bug-forensics",
    "issue-to-spec",
]
EXTENDED = sorted([*LEGACY, "alk-spec", "alk-run", "alk-verify"])


def profile_for(skills: list[str], **options: Any) -> dict[str, Any]:
    profile: dict[str, Any] = _profile()
    profile["package"].pop("skillSet", None)
    profile["package"].update(requiredSkills=skills, **options)
    profile.pop("profileDigest")
    profile["profileDigest"] = canonical_digest(profile)
    return profile


def make_package(root: Path, names: list[str]) -> None:
    manifest = json.dumps({"name": "agent-lifecycle-kit", "version": "2.55.0"})
    for relative in ("plugin.json", ".codex-plugin/plugin.json"):
        path = root / relative
        path.parent.mkdir(exist_ok=True)
        path.write_text(manifest, encoding="utf-8")
    for name in names:
        directory = root / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text("# skill", encoding="utf-8")


class PluginSkillSetsTests(unittest.TestCase):
    def test_only_explicit_matching_marker_enables_procedures(self) -> None:
        invalid = [
            profile_for(EXTENDED),
            profile_for(LEGACY, skillSet="procedures-v1"),
            profile_for(EXTENDED[::-1], skillSet="procedures-v1"),
            profile_for([*EXTENDED, "extra"], skillSet="procedures-v1"),
            *(profile_for(LEGACY, skillSet=value) for value in (None, [], "unknown")),
        ]
        for profile in invalid:
            with self.subTest(package=profile["package"]):
                self.assertEqual(validate_qualification_profile(profile)["status"], "FAIL")
                with self.assertRaises(LifecycleError) as failure:
                    build_offline_qualification_receipt(package_root=Path(), profile=profile, package_result={})
                self.assertEqual(failure.exception.code, "plugin-qualification-profile-invalid")

    def test_package_and_report_must_independently_match_the_profile(self) -> None:
        for profile in (profile_for(LEGACY), profile_for(EXTENDED, skillSet="procedures-v1")):
            required = profile["package"]["requiredSkills"]
            for observed in (LEGACY, EXTENDED):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    make_package(root, observed)
                    for reported, status in ((LEGACY, "PASS"), (EXTENDED, "PASS"), (required, "FAIL")):
                        receipt = build_offline_qualification_receipt(
                            package_root=root,
                            profile=profile,
                            package_result={"skillNames": reported, "status": status},
                        )
                        valid = observed == required == reported and status == "PASS"
                        self.assertEqual(receipt["status"], "OFFLINE_VALIDATED" if valid else "BLOCKED")
                        self.assertEqual(receipt["processCalls"], 0)
                        self.assertEqual(receipt["requiredSkillCount"], len(required))
                        self.assertEqual(receipt["packageSkillCount"], len(observed))
                    probe = run_agent_plugin_qualification_probe(
                        package_root=root,
                        project_root=root,
                        profile=profile,
                        command_runner=lambda *_: {"status": "PASS", "exitCode": 0, "stdout": "codex 1.68.0"},
                    )
                    self.assertEqual(probe["status"], "QUALIFIED" if observed == required else "BLOCKED")

    def test_linked_directories_are_blocked_before_inventory(self) -> None:
        for relative in (".", "skills", "skills/alk-run"):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "package"
                root.mkdir()
                make_package(root, EXTENDED)
                link = root / relative
                target = Path(tmp) / "external"
                link.rename(target)
                (target / "private-name").mkdir()
                try:
                    link.symlink_to(target, target_is_directory=True)
                except OSError as exc:
                    self.skipTest(str(exc))
                for status in ("PASS", "FAIL"):
                    receipt = build_offline_qualification_receipt(
                        package_root=root,
                        profile=profile_for(EXTENDED, skillSet="procedures-v1"),
                        package_result={"skillNames": EXTENDED, "status": status},
                    )
                    self.assertEqual(receipt["status"], "BLOCKED")
                    self.assertEqual(receipt["packageSkillCount"], 0)
                    self.assertIsNone(receipt["packageDigest"])
                    self.assertEqual(receipt["processCalls"], 0)
                    self.assertNotIn("private-name", json.dumps(receipt))
