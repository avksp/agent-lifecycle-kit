from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow.artifacts import evidence_artifact_path
from tests.cli.helpers import _run_cli


class PlanScaffoldCommandTests(unittest.TestCase):
    def test_full_package_roundtrip_and_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tasks").mkdir()
            package = root / "tasks/demo"
            args = [
                "plan",
                "scaffold",
                "--repository-root",
                str(root),
                "--out",
                "tasks/demo",
                "--artifact-root",
                "work/demo",
                "--author",
                "author",
                "--owner",
                "owner",
                "--base-ref",
                "main",
                "--base-sha",
                "1" * 40,
            ]
            for options in (["--remediation-mode", "ask"], ["--max-task-attempts", "11"]):
                code, error = _run_cli(args + options)
                self.assertEqual(code, 2, error)
                self.assertEqual(error["code"], "plan-remediation-policy-invalid")
                self.assertFalse(package.exists())

            enabled = root / "tasks/enabled"
            alternate = ["tasks/enabled" if arg == "tasks/demo" else arg for arg in args]
            code, draft = _run_cli([*alternate, "--remediation-mode", "bounded-auto", "--max-task-attempts", "2"])
            self.assertEqual(code, 0, draft)
            enabled_manifest = json.loads((enabled / "plan.manifest.json").read_bytes())
            policy = enabled_manifest["orchestration"]
            self.assertEqual((policy["remediationMode"], policy["maxTaskAttempts"]), ("bounded-auto", 2))
            self.assertEqual(draft["remediationPolicy"]["onRework"], "task-review-apply")
            self.assertIn(
                "remediationMode=bounded-auto, maxTaskAttempts=2", (enabled / "review-request.md").read_text()
            )

            asked = root / "tasks/asked"
            ask_args = ["tasks/asked" if arg == "tasks/demo" else arg for arg in args]
            code, ask_draft = _run_cli([*ask_args, "--remediation-mode", "ask", "--max-task-attempts", "3"])
            self.assertEqual(code, 0, ask_draft)
            ask_manifest = json.loads((asked / "plan.manifest.json").read_bytes())
            ask_policy = ask_manifest["orchestration"]
            self.assertEqual((ask_policy["remediationMode"], ask_policy["maxTaskAttempts"]), ("ask", 3))
            for manifest in (enabled_manifest, ask_manifest):
                template = manifest["acceptance"]["evidence"][0]["artifactPath"]
                self.assertEqual(template, "work/demo/attempt-{attempt}/evidence.json")
                self.assertEqual(
                    [evidence_artifact_path(template, n) for n in (1, 2)],
                    ["work/demo/attempt-1/evidence.json", "work/demo/attempt-2/evidence.json"],
                )

            code, receipt = _run_cli(args)
            self.assertEqual(code, 0, receipt)
            saved_manifest = json.loads((package / "plan.manifest.json").read_bytes())
            saved = saved_manifest["orchestration"]
            self.assertEqual((saved["remediationMode"], saved["maxTaskAttempts"]), ("off", 1))
            default_path = saved_manifest["acceptance"]["evidence"][0]["artifactPath"]
            self.assertEqual(default_path, "work/demo/evidence.json")
            default = receipt["remediationPolicy"]
            self.assertEqual((default["remediationMode"], default["maxTaskAttempts"]), ("off", 1))
            self.assertEqual(default["remediationModeSource"], "manifest")
            self.assertEqual(receipt["status"], "DRAFT")
            self.assertEqual(
                receipt["placeholders"],
                [
                    "ALK_FILL_ACCEPTANCE",
                    "ALK_FILL_AUTHOR_RUN",
                    "ALK_FILL_EVIDENCE",
                    "ALK_FILL_PLAN_TITLE",
                    "ALK_FILL_RELEASE_IMPACT",
                    "ALK_FILL_REQUIREMENT",
                    "ALK_FILL_REVIEWER",
                    "ALK_FILL_VALIDATION_COMMAND",
                    "ALK_FILL_WORKSTREAM_TITLE",
                    "ALK_FILL_WRITE_PATH",
                ],
            )
            self.assertFalse(receipt["authorityClaimed"])
            self.assertFalse(receipt["modelCallsStarted"])
            self.assertEqual(
                {p.name for p in package.iterdir()},
                {
                    "plan.manifest.json",
                    "specification.md",
                    "00-developer-overview.md",
                    "acceptance-criteria.md",
                    "review-request.md",
                },
            )
            baseline = {p.name: p.read_bytes() for p in package.iterdir()}
            code, refusal = _run_cli(args)
            self.assertEqual((code, refusal["code"]), (2, "scaffold-output-exists"))
            self.assertEqual({p.name: p.read_bytes() for p in package.iterdir()}, baseline)
            manifest = package / "plan.manifest.json"
            code, result = _run_cli(["plan", "check", "--manifest", str(manifest)])
            self.assertEqual(code, 2)
            [blocked] = [b for b in result["details"]["blockers"] if b["code"] == "scaffold-placeholders-unfilled"]
            self.assertEqual(blocked["context"]["names"], receipt["placeholders"])
            content = manifest.read_text(encoding="utf-8")
            for marker in receipt["placeholders"]:
                content = content.replace(marker, marker.removeprefix("ALK_FILL_").lower())
            manifest.write_text(json.dumps(json.loads(content)), encoding="utf-8")
            code, result = _run_cli(["plan", "check", "--manifest", str(manifest)])
            self.assertEqual(code, 0, result)
            code, result = _run_cli(["plan", "verify", "--manifest", str(manifest), "--repository-root", str(root)])
            self.assertEqual(code, 0, result)
            moved = root / "tasks/moved"
            shutil.copytree(package, moved)
            code, result = _run_cli(
                ["plan", "verify", "--manifest", str(moved / manifest.name), "--repository-root", str(root)]
            )
            self.assertEqual(code, 2)
            [error] = result["details"]["verification"]["blockers"]
            self.assertEqual(error["code"], "plan-manifest-path-mismatch")
            self.assertIn("tasks/moved/plan.manifest.json", str(error))
            self.assertIn("tasks/demo", str(error))
            self.assertFalse((root / "work").exists())

    def test_hidden_and_escaping_destinations_refuse(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".git").mkdir()
            for out in (".git/plan", "../outside"):
                with self.subTest(out=out):
                    code, _ = _run_cli(
                        [
                            "plan",
                            "scaffold",
                            "--repository-root",
                            str(root),
                            "--out",
                            out,
                            "--artifact-root",
                            "work/demo",
                            "--author",
                            "author",
                            "--owner",
                            "owner",
                            "--base-ref",
                            "main",
                            "--base-sha",
                            "1" * 40,
                        ]
                    )
                    self.assertEqual(code, 2)
            self.assertEqual(list((root / ".git").iterdir()), [])

    def test_scaffold_refuses_without_atomic_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tasks").mkdir()
            with patch(
                "agent_lifecycle.contracts.authority_io._directory_no_replace",
                side_effect=LifecycleError("authority-directory-publish-unavailable", "unsupported filesystem"),
            ):
                code, receipt = _run_cli(
                    [
                        "plan",
                        "scaffold",
                        "--repository-root",
                        str(root),
                        "--out",
                        "tasks/demo",
                        "--artifact-root",
                        "work/demo",
                        "--author",
                        "author",
                        "--owner",
                        "owner",
                        "--base-ref",
                        "main",
                        "--base-sha",
                        "1" * 40,
                    ]
                )
            self.assertEqual((code, receipt["code"]), (2, "authority-directory-publish-unavailable"))
            self.assertEqual(list((root / "tasks").iterdir()), [])
