from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.cli.helpers import _run_cli

_ROOT = Path(__file__).resolve().parents[2]
_FIXTURE = _ROOT / "tests/planning/fixtures/full-s2-plan.json"


class PlanCheckOutputTests(unittest.TestCase):
    def test_remediation_projection_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plan.json"
            manifest = json.loads(_FIXTURE.read_bytes())
            policy = manifest.setdefault("orchestration", {})
            policy.pop("remediationMode", None)
            policy.pop("maxTaskAttempts", None)
            for settings in ({}, {"maxTaskAttempts": 2}, {"remediationMode": "ask"}, {"remediationMode": []}):
                policy.update(settings)
                original = json.dumps(manifest).encode()
                path.write_bytes(original)
                code, receipt = _run_cli(["plan", "check", "--manifest", str(path)])
                self.assertEqual(path.read_bytes(), original)
                if settings.get("remediationMode") == []:
                    self.assertEqual(code, 2, receipt)
                    self.assertEqual(receipt["code"], "plan-manifest-contract-failed")
                    continue
                self.assertEqual(code, 0, receipt)
                summary = receipt["remediationPolicy"]
                self.assertFalse(summary["authorityClaimed"])
                for key in ("remediationMode", "maxTaskAttempts"):
                    self.assertEqual(summary[key + "Source"], "manifest" if key in policy else "default")
                self.assertEqual("hint" in summary, "remediationMode" not in policy)
                self.assertEqual(
                    summary["onRework"], "task-review-apply" if "remediationMode" in policy else "plan-amendment"
                )

    def test_attempt_paths_are_checked_before_freeze_without_writing(self) -> None:
        manifest = json.loads(_FIXTURE.read_bytes())
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plan.json"

            def check(mode, attempts, first, second):
                manifest["orchestration"] = {"remediationMode": mode, "maxTaskAttempts": attempts}
                manifest["acceptance"]["evidence"] = [
                    {"id": f"EV-0{i}", "artifactPath": template}
                    for i, template in enumerate((first, second, "unused.json"), 1)
                ]
                original = json.dumps(manifest).encode()
                path.write_bytes(original)
                code, result = _run_cli(["plan", "check", "--manifest", str(path)])
                self.assertEqual(code, 0, result)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(result["remediationPolicy"]["authorityClaimed"])
                return result["remediationPolicy"]

            a, b = "logs/a{attempt}", "logs/a{attempt}0"
            self.assertNotIn("warning", check("off", 1, "fixed", "fixed"))
            self.assertNotIn("warning", check("bounded-auto", 9, a, b))
            self.assertNotIn("warning", check("ask", 2, a, "logs/b{attempt}"))
            fixed = check("ask", 2, "fixed", b)["warning"]
            self.assertEqual(fixed["code"], "evidence-path-collision")
            self.assertIn("attempt-{attempt}/", fixed["hint"])
            self.assertNotIn("fixed", str(fixed))
            for attempt, name in enumerate(("first", "second"), 1):
                self.assertEqual(fixed[name], {"taskId": "WS-01", "evidenceId": "EV-01", "attempt": attempt})
            overlap = check("bounded-auto", 10, a, b)["warning"]
            self.assertEqual(overlap["first"], {"taskId": "WS-01", "evidenceId": "EV-01", "attempt": 10})
            self.assertEqual(overlap["second"], {"taskId": "WS-01", "evidenceId": "EV-02", "attempt": 1})

            manifest["workstreams"] = [
                {
                    "id": f"WS-0{i}",
                    "acceptanceIds": [f"AC-0{i}"],
                    "evidenceIds": [f"EV-0{i}"],
                    "dependsOn": [],
                    "writes": [f"src/{i}.py"],
                }
                for i in (1, 2)
            ]
            shared = check("ask", 2, a, "LOGS/A{attempt}")["warning"]
            self.assertEqual(shared["first"]["taskId"], "WS-01")
            self.assertEqual(shared["second"], {"taskId": "WS-02", "evidenceId": "EV-02", "attempt": 1})

    def test_named_checks_are_projection_of_existing_completeness(self) -> None:
        code, result = _run_cli(["plan", "check", "--manifest", str(_FIXTURE)])
        self.assertEqual(code, 0, result)
        self.assertEqual(result["schemaVersion"], "agent-plan-check.v1")
        self.assertIsNone(result["lock"])
        self.assertEqual(result["requiredChecks"], result["manifest"]["completeness"]["requiredChecks"])
        self.assertEqual(result["blockers"], [])

    def test_quoted_scaffold_marker_is_valid_authored_prose(self) -> None:
        manifest = json.loads(_FIXTURE.read_bytes())
        manifest["specification"]["requirements"][0]["description"] = (
            "The operator guide quotes the literal ALK_FILL_REQUIREMENT marker."
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plan.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            code, result = _run_cli(["plan", "check", "--manifest", str(path)])
        self.assertEqual(code, 0, result)
        self.assertEqual(result["blockers"], [])
        self.assertEqual(result["requiredChecks"], result["manifest"]["completeness"]["requiredChecks"])

    def test_failed_completeness_keeps_original_details_and_adds_projection(self) -> None:
        manifest = json.loads(_FIXTURE.read_bytes())
        manifest["workstreams"][0]["evidenceIds"] = []
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plan.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            code, result = _run_cli(["plan", "check", "--manifest", str(path)])
        self.assertEqual((code, result["code"]), (2, "plan-completeness-failed"))
        details = result["details"]
        for key in ("requiredChecks", "blockers"):
            self.assertEqual(details[key], details["validation"][key])
        rule = next(b for b in details["blockers"] if b["code"] == "traceability-owner-count")
        self.assertTrue(rule["context"]["reference"].endswith("#one-owner-per-id"))

    def test_profiles_present_rule_in_both_languages(self) -> None:
        code, result = _run_cli(["plan", "package-profiles"])
        self.assertEqual(code, 0, result)
        rule = result["traceabilityOwnerRule"]
        self.assertIn("exactly one", rule["en"])
        self.assertIn("ровно один", rule["ru"])
