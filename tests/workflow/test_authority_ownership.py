"""Verify observed controller records during managed audit and acceptance."""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import canonical_bytes, canonical_digest
from agent_lifecycle.contracts.workflow_storage import task_evidence
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow.test_plan_ownership import _audit, _audit_inputs


class AuthorityOwnershipTests(unittest.TestCase):
    def test_native_state_and_migration_are_checked_again_at_acceptance(self):
        for version in (4, 5):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                state, _, command = _audit(self, Path.cwd(), False, typed=True, visible_state=version)
                journal = Path("events.jsonl")
                files = [journal]
                if version == 5:
                    files.append(Path(load_state(state)["storageMigration"]["backupPath"]))
                for path in files:
                    original = path.read_bytes()
                    path.write_bytes(original + b" ")
                    before = state.read_bytes(), journal.read_bytes(), path.read_bytes()
                    rc, response = _run_cli(command)
                    self.assertNotEqual(rc, 0, response)
                    self.assertEqual((state.read_bytes(), journal.read_bytes(), path.read_bytes()), before)
                    path.write_bytes(original)
                rc, response = _run_cli(command)
                self.assertEqual(rc, 0, response)
                current = load_state(state)
                self.assertEqual(current["phase"], "FINAL_AUDIT")
                receipt = task_evidence(Path.cwd(), current, current["tasks"][0], "ownershipReceipt")
                entries = receipt["entries"]
                runtime = {e["path"] for e in entries if e["category"] == "runtime-artifact"}
                self.assertTrue({"run.state.json", "events.jsonl", "work/audit.json"} <= runtime)
                if version == 5:
                    self.assertIn(current["storageMigration"]["backupPath"], runtime)

    def test_audit_refuses_inconsistent_authority_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            state, _, command, _, _, report, _ = _audit_inputs(self, Path.cwd(), False, typed=True, visible_state=5)
            journal = Path("events.jsonl")
            backup = Path(load_state(state)["storageMigration"]["backupPath"])
            for path in (journal, backup):
                with self.subTest(path=path):
                    raw = path.read_bytes()
                    path.write_bytes(raw + b" ")
                    before = state.read_bytes(), journal.read_bytes(), backup.read_bytes()
                    rc, audit = _run_cli(command)
                    self.assertEqual(rc, 0, audit)
                    self.assertEqual(audit["status"], "FAIL")
                    self.assertEqual((state.read_bytes(), journal.read_bytes(), backup.read_bytes()), before)
                    Path(report).unlink()
                    path.write_bytes(raw)

    def test_visible_report_must_match_the_review_and_result(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            state, _, command = _audit(self, Path.cwd(), False, typed=True, visible_state=4)
            report = Path("work/audit.json")
            original = report.read_bytes()
            before = state.read_bytes(), Path("events.jsonl").read_bytes()
            for field in ("review", "result"):
                with self.subTest(field=field):
                    value = json.loads(original)
                    value[field]["sha256"] = "a" * 64
                    value.pop("reportDigest")
                    value["reportDigest"] = canonical_digest(value)
                    report.write_bytes(canonical_bytes(value) + b"\n")
                    rc, response = _run_cli(command)
                    self.assertNotEqual(rc, 0, response)
                    self.assertEqual((state.read_bytes(), Path("events.jsonl").read_bytes()), before)
