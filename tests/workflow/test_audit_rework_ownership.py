"""A valid negative review does not make controller paths unowned."""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import canonical_bytes
from tests.cli.helpers import _run_cli
from tests.workflow.test_plan_ownership import _audit_inputs


class AuditReworkOwnershipTests(unittest.TestCase):
    def test_rework_keeps_native_scope_and_reports_neighbors(self):
        for version in (4, 5):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                state, _, command, _, review_path, report, _ = _audit_inputs(
                    self, Path.cwd(), False, typed=True, visible_state=version
                )
                path = Path(review_path)
                review = json.loads(path.read_bytes())
                review.update(
                    verdict="REWORK",
                    findings=[{"id": "F1", "severity": "HIGH", "status": "open", "message": "revise result"}],
                )
                path.write_bytes(canonical_bytes(review) + b"\n")
                journal = Path("events.jsonl")
                before = state.read_bytes(), journal.read_bytes()
                rc, audit = _run_cli(command)
                self.assertEqual(rc, 0, audit)
                self.assertEqual(audit["verdict"], "REWORK", audit["blockers"])
                self.assertEqual(audit["status"], "FAIL")
                self.assertEqual(audit["ownership"]["status"], "PASS")
                self.assertIn("task-review-not-accepted", {item["code"] for item in audit["blockers"]})
                Path(report).unlink()
                other = path.with_name("extra.json")
                other.write_bytes(b"{}\n")
                rc, audit = _run_cli(command)
                self.assertEqual(rc, 0, audit)
                self.assertEqual(audit["verdict"], "CONTRACT_CHANGE")
                issue = next(b for b in audit["blockers"] if b["code"] == "implementation-write-scope-violation")
                self.assertEqual(issue["context"]["violations"], [{"category": "unowned", "path": other.as_posix()}])
                self.assertEqual((state.read_bytes(), journal.read_bytes()), before)

    def test_scope_context_bounds_details_but_preserves_totals(self):
        from agent_lifecycle.audit.implementation import _scope_context

        entries = [{"path": f"work/{n:02}.json", "category": "unowned"} for n in reversed(range(37))]
        entries.append({"path": "events.jsonl", "category": "runtime-artifact"})
        summary = {"byCategory": {"unowned": 37, "runtime-artifact": 1}, "total": 38}
        result = _scope_context({"summary": summary, "entries": entries})
        self.assertEqual(result["omittedViolations"], 17)
        self.assertEqual(result["violations"], list(reversed(entries[:-1]))[:20])
        self.assertEqual(result["total"], 38)
        self.assertNotIn("violations", summary)

    def test_untyped_worker_logs_require_exact_scope_and_snapshot(self):
        from tests.workflow.test_plan_ownership import _audit

        for mode, code in (("paths", "implementation-write-scope-violation"), ("late", "task-result-stale-file-set")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                _, _, command, *_ = _audit_inputs(self, Path.cwd(), False, visible_state=4, legacy=mode)
                rc, audit = _run_cli(command)
                self.assertEqual(rc, 0, audit)
                self.assertEqual(audit["status"], "FAIL")
                self.assertIn(code, {b["code"] for b in audit["blockers"]})
        for version in (4, 5):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                state, _, command = _audit(self, Path.cwd(), False, visible_state=version, legacy="scoped")
                path = Path("work/EV-01.json")
                raw = path.read_bytes()
                before = state.read_bytes(), Path("events.jsonl").read_bytes()
                path.write_bytes(b"{}\n")
                rc, result = _run_cli(command)
                self.assertNotEqual(rc, 0, result)
                self.assertEqual((state.read_bytes(), Path("events.jsonl").read_bytes()), before)
                path.write_bytes(raw)
                rc, result = _run_cli(command)
                self.assertEqual(rc, 0, result)
