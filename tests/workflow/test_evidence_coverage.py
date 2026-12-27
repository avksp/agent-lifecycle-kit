"""Completeness of task logs with explicit paths and no typed validation."""

import contextlib
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, write_json_create
from agent_lifecycle.workflow.audit_evidence import validate_task_evidence_paths
from tests.cli.helpers import _run_cli
from tests.workflow.test_plan_ownership import _audit_inputs


class EvidenceCoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ids = [f"EV-{i}" for i in range(6)]
        self.task = {"id": "WS", "evidenceIds": self.ids, "attempt": 2}
        self.entries = [{"id": key, "artifactPath": "logs/{attempt}/" + key + ".json"} for key in self.ids]
        self.paths = [row["artifactPath"].replace("{attempt}", "2") for row in self.entries]
        for key, path in zip(self.ids, self.paths, strict=True):
            write_json_create(self.root / path, {"evidenceId": key, "attempt": 2})

    def check_paths(self, paths):
        manifest = {"acceptance": {"evidence": self.entries}}
        return validate_task_evidence_paths(self.root, manifest, {}, self.task, {}, None, paths)

    def test_attempt_placeholder_requires_positive_integer(self):
        for attempt in (None, False, True, 0, -1, 2.0, "2"):
            with self.subTest(attempt=attempt), self.assertRaises(LifecycleError) as caught:
                self.task["attempt"] = attempt
                self.check_paths(self.paths)
            self.assertEqual(caught.exception.code, "evidence-contract-invalid")

    def test_missing_by_id_in_frozen_order(self):
        for count in (0, 1, 5, 6):
            with self.subTest(count=count):
                summary = self.check_paths(self.paths[:count][::-1])
                self.assertEqual(summary["missingEvidenceIds"], self.ids[count:])
                self.assertEqual(len(summary["suppliedEvidence"]), count)

    def test_duplicate_foreign_and_previous_attempt(self):
        for name in ("other.json", "logs/1/EV-0.json"):
            write_json_create(self.root / name, {"evidenceId": "EV-0"})
        for paths in ([self.paths[0]] * 2, ["other.json"], ["logs/1/EV-0.json"]):
            with self.subTest(paths=paths), self.assertRaises(LifecycleError):
                self.check_paths(paths)

    def test_optional_log_fields_must_agree(self):
        for i, payload in enumerate(({"evidenceId": "EV-3"}, {"attempt": 1}, {"attempt": 2.0}, {"taskId": "OTHER"})):
            path = f"log-{i}.json"
            self.entries[0]["artifactPath"] = path
            write_json_create(self.root / path, payload)
            with self.subTest(payload=payload), self.assertRaises(LifecycleError):
                self.check_paths([path])

    def test_distinct_descriptors_and_legacy_without_paths(self):
        self.entries[1]["artifactPath"] = self.paths[0]
        with self.assertRaises(LifecycleError):
            self.check_paths(self.paths[:1])
        self.entries = [{"id": key} for key in self.ids]
        self.assertEqual(self.check_paths([])["missingEvidenceIds"], self.ids)
        self.assertEqual(self.check_paths(self.paths[:1])["missingEvidenceIds"], [])

    def test_mixed_declarations_and_duplicate_ids_fail_clearly(self):
        self.entries[1].pop("artifactPath")
        with self.assertRaises(LifecycleError) as caught:
            self.check_paths(self.paths)
        self.assertEqual(caught.exception.code, "evidence-contract-invalid")
        self.entries[1] = dict(self.entries[0], artifactPath=self.paths[1])
        with self.assertRaises(LifecycleError) as caught:
            self.check_paths(self.paths)
        self.assertEqual(caught.exception.code, "evidence-id-duplicate")


class EvidenceAuditTests(unittest.TestCase):
    def test_audit_names_the_omitted_log(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            _, _, command, *_ = _audit_inputs(self, Path.cwd(), False, legacy="scoped", visible_state=4)
            i = command.index("work/EV-02.json")
            del command[i - 1 : i + 1]
            rc, report = _run_cli(command)
            self.assertEqual(rc, 0, report)
            self.assertEqual(report["evidence"]["missingEvidenceIds"], ["EV-02"])
            self.assertEqual({item["code"] for item in report["blockers"]}, {"implementation-evidence-missing"})
            self.assertEqual(report["status"], "FAIL")
            Path(command[-1]).unlink()
            (Path.cwd() / "work/extra.json").write_text("{}\n")
            rc, report = _run_cli(command)
            self.assertEqual(rc, 0, report)
            self.assertIn("implementation-write-scope-violation", {item["code"] for item in report["blockers"]})
            unowned = {row["path"] for row in report["ownership"]["report"]["entries"] if row["category"] == "unowned"}
            self.assertEqual(unowned, {"work/extra.json"})

    def test_recheck_requires_complete_summary_without_claiming_worker_paths(self):
        from agent_lifecycle.workflow.implementation_audit_gate import _revalidate_task_evidence_report
        from agent_lifecycle.workflow.state import load_state

        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            path, _, command, *_ = _audit_inputs(self, Path.cwd(), False, legacy="scoped", visible_state=4)
            rc, report = _run_cli(command)
            self.assertEqual(rc, 0, report)
            self.assertEqual(report["status"], "PASS")
            state = load_state(path)
            task = state["tasks"][0]
            self.assertEqual(_revalidate_task_evidence_report(path, state, task, report), set())
            report["evidence"]["suppliedEvidence"].pop()
            with self.assertRaises(LifecycleError) as caught:
                _revalidate_task_evidence_report(path, state, task, report)
            self.assertEqual(caught.exception.code, "evidence-contract-invalid")
