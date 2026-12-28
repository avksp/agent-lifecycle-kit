from __future__ import annotations

import json
import tempfile
import unittest
from functools import partial
from pathlib import Path

from agent_lifecycle.adapter_sessions.task_intake import start_adapter_task
from agent_lifecycle.adapter_sessions.unified_start import start_lifecycle
from agent_lifecycle.contracts import LifecycleError


class AdapterTaskIntakePlanningTests(unittest.TestCase):
    def test_import_reports_bounded_read_for_oversized_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "task.md"
            task.write_bytes(b"secret" * 10)
            result = start_adapter_task(adapter_id="codex", task_file=task, max_input_bytes=16)
        self.assertEqual(result["status"], "BLOCKED")
        blocker = result["reviewBlockers"][0]
        self.assertEqual(blocker["code"], "planning-import-input-cap-exceeded")
        self.assertEqual((blocker["inputBytes"], blocker["cap"]), (17, 16))
        self.assertIn("at least 17 bytes", blocker["message"])
        self.assertNotIn("secret", str(blocker))

    def test_start_explains_limits_without_echoing_input(self) -> None:
        profile = {
            "schemaVersion": "agent-project-workflow-profile.v1",
            "profileId": "demo",
            "defaultAdapter": "codex",
            "defaultMode": "auto",
            "defaultRisk": "auto",
            "policies": {},
            "stages": {},
        }
        cases: list[tuple[str, int, str, dict[str, int | str], str]] = [
            (
                "- ok\n- " + "я" * 181,
                4096,
                "planning-import-text-cap-exceeded",
                {"field": "requirements", "index": 2, "chars": 181, "cap": 180},
                "characters",
            ),
            (
                "- secret\n" * 9,
                4096,
                "planning-import-item-cap-exceeded",
                {"field": "requirements", "count": 9, "cap": 8},
                "items",
            ),
            ("я" * 10, 16, "start-task-input-too-large", {"minimumInputBytes": 17, "cap": 16}, "at least 17 bytes"),
        ]
        for mode in ("research", "review"):
            for text, limit, code, fields, units in cases:
                with self.subTest(mode=mode, code=code), tempfile.TemporaryDirectory() as tmp:
                    start = partial(
                        start_lifecycle,
                        adapter_id="codex",
                        mode=mode,
                        task_text=text,
                        max_input_bytes=limit,
                        project_root=Path(tmp),
                        project_profile=profile,
                    )
                    if code != "start-task-input-too-large":
                        with self.assertRaises(LifecycleError) as raised:
                            start()
                        error = raised.exception
                        self.assertEqual(error.code, code)
                        self.assertEqual(error.details, {"code": code, **fields})
                        self.assertIn(units, error.message)
                        self.assertIn("same package ID", error.message)
                        self.assertNotIn("я", str(error))
                        self.assertNotIn("secret", str(error))
                        self.assertEqual(list(Path(tmp).iterdir()), [])
                        continue
                    result = start()
                    self.assertEqual(result["status"], "BLOCKED")
                    self.assertFalse(result["modelCallsStarted"])
                    self.assertFalse(result["hostLaunchStarted"])
                    self.assertEqual(result["blockers"], result["startReceipt"]["blockers"])
                    (blocker,) = result["blockers"]
                    self.assertIn(units, blocker["message"])
                    self.assertIn("reference", blocker["message"])
                    self.assertNotIn("я", blocker["message"])
                    self.assertNotIn("secret", blocker["message"])
                    self.assertEqual(blocker, {"code": code, **fields, "message": blocker["message"]})

    def test_markdown_file_becomes_review_gated_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "task.md"
            task.write_text("# Feature\n\n- Add a small command entrypoint\n", encoding="utf-8")

            receipt = start_adapter_task(adapter_id="codex", task_file=task)

        self.assertEqual(receipt["status"], "REVIEW_REQUIRED")
        self.assertEqual(receipt["input"]["label"], "task.md")
        self.assertEqual(receipt["planningImport"]["candidateLifecycleStatus"], "DRAFT_REQUIRES_REVIEW")
        self.assertTrue(receipt["freezeBlocked"])

    def test_draft_plan_file_is_not_executable_authority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "plan.manifest.json"
            plan.write_text(
                json.dumps(
                    {
                        "schemaVersion": "agent-plan-manifest.v1",
                        "status": "DRAFT",
                        "package": {"title": "Draft"},
                        "specification": {"requirements": [{"description": "Review before execution"}]},
                    }
                ),
                encoding="utf-8",
            )

            receipt = start_adapter_task(adapter_id="codex", task_file=plan)

        self.assertEqual(receipt["status"], "REVIEW_REQUIRED")
        self.assertFalse(receipt["executionStarted"])
        self.assertFalse(receipt["lifecycleCoverageClaimed"])


if __name__ == "__main__":
    unittest.main()
