from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools.release.agent_plugin_package import PROCEDURES, ROUTER_SKILLS, build_package, validate_package
from tools.release.validate_agent_plugin_profiles import validate_profiles
from tools.release.validate_agent_plugin_qualification import main as offline_main

from agent_lifecycle.contracts import canonical_digest, read_json_object
from agent_lifecycle.host_protocol.agent_plugin_qualification import build_offline_qualification_receipt

ROOT = Path(__file__).resolve().parents[2]


class AgentPluginQualificationReleaseTests(unittest.TestCase):
    def test_profile_release_validator_covers_three_clients(self) -> None:
        result = validate_profiles(
            [ROOT / "adapters" / adapter / "agent_plugin_profile.json" for adapter in ("codex", "claude", "cursor")]
        )
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(len(result["checks"]), 3)

    def test_offline_cli_requires_the_profile_skill_set_without_relaxing_release_validation(self) -> None:
        current = ROOT / "adapters/codex/agent_plugin_profile.json"
        profile = read_json_object(current)
        del profile["package"]["skillSet"]
        profile["package"]["requiredSkills"] = list(ROUTER_SKILLS)
        del profile["profileDigest"]
        profile["profileDigest"] = canonical_digest(profile)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "legacy.json"
            legacy.write_text(json.dumps(profile), encoding="utf-8")
            package = root / "package"
            build_package(root=ROOT, version="2.54.0", output=package)
            for expected in (current, legacy):
                if expected == legacy:
                    for name in PROCEDURES:
                        (package / "skills" / name).rename(root / name)
                self.assertEqual(validate_package(package)["status"], "PASS" if expected == current else "FAIL")
                for selected in (current, legacy):
                    evidence = root / f"{expected.stem}-{selected.stem}.json"
                    argv = [
                        "qualify",
                        "--package",
                        str(package),
                        "--version",
                        "2.54.0",
                        "--profile",
                        str(selected),
                        "--evidence",
                        str(evidence),
                    ]
                    with self.subTest(package=expected.stem, profile=selected.stem):
                        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
                            code = offline_main()
                        self.assertEqual(code, 0 if selected == expected else 1)
                        result = read_json_object(evidence)
                        self.assertEqual(result["status"], "PASS" if selected == expected else "FAIL")
                        self.assertFalse(result["modelCallsStarted"])

    def test_offline_receipt_has_no_host_authority(self) -> None:
        profile = read_json_object(ROOT / "adapters/codex/agent_plugin_profile.json")
        receipt = build_offline_qualification_receipt(
            package_root=ROOT / "skills",
            profile=profile,
            package_result={"status": "FAIL", "blockers": [{"code": "test-only"}], "skillNames": []},
        )
        self.assertEqual(receipt["status"], "BLOCKED")
        self.assertFalse(receipt["managedLaunchProofClaimed"])
        self.assertFalse(receipt["modelCallsStarted"])


if __name__ == "__main__":
    unittest.main()
