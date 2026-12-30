"""Visible Git history must remain verifiable without authorizing additional writes."""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import canonical_bytes, canonical_digest, write_json_create
from agent_lifecycle.workflow import commit_task_result, start_task
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow.helpers import _fresh_result, _review
from tests.workflow.test_plan_ownership import _audit_inputs, _write_receipts


class AttemptOwnershipTests(unittest.TestCase):
    def test_rework_preserves_only_verified_history(self):
        self._exercise(shared=False)

    def test_current_receipt_cannot_replace_archived_bytes_at_fixed_path(self):
        self._exercise(shared=True)

    def test_reference_storage_retains_the_prior_change_set(self):
        self._exercise(shared=False, version=5)

    def _exercise(self, *, shared, version=4):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            state, _, command, opts, review, audit, rev = _audit_inputs(
                self,
                root,
                False,
                typed=True,
                visible_state=version,
                evidence_dir="work/shared" if shared else "work/attempt-{attempt}",
                remediation=True,
            )
            first = json.loads(Path(review).read_bytes())
            first.update(
                verdict="REWORK", findings=[dict(id="F1", status="open", severity="HIGH", message="improve test")]
            )
            Path(review).write_bytes(canonical_bytes(first) + b"\n")
            rc, report = _run_cli(command)
            self.assertEqual(rc, 0, report)
            self.assertEqual(report["verdict"], "REWORK")
            if version == 5:
                report["verdict"] = "BLOCKED"
                report.pop("reportDigest")
                report["reportDigest"] = canonical_digest(report)
                Path(audit).write_bytes(canonical_bytes(report) + b"\n")
            history = {
                p: p.read_bytes()
                for p in (
                    Path(review),
                    Path(audit),
                    Path(review.replace("review", "result")),
                    *Path("work/shared" if shared else "work/attempt-1").glob("*.json"),
                )
            }
            self.assertEqual(len(history), 5)

            def common(op):
                return dict(
                    operation_id=op,
                    expected_revision=load_state(state)["stateRevision"],
                    source_revision=rev,
                    task_id="WS-01",
                    reason="fixture",
                )

            def apply(name, audit_path, *args):
                return _run_cli(
                    [
                        "workflow",
                        "task-review-apply",
                        *opts,
                        *args,
                        "--review",
                        name,
                        "--implementation-audit",
                        audit_path,
                        "--expected-revision",
                        str(load_state(state)["stateRevision"]),
                        "--operation-id",
                        "apply-" + Path(name).parent.name,
                        "--source-revision",
                        rev,
                        "--reason",
                        "fixture",
                    ]
                )

            ids = sorted({"F1"} | {f["id"] for f in report["findings"]})
            rc, response = apply(review, audit, *(v for key in ids for v in ("--finding-id", key)))
            self.assertEqual(rc, 0, response)
            archived = load_state(state)["tasks"][0]["attemptHistory"][0]
            self.assertEqual("resultChangeSetEvidence" in archived, version == 5)
            self.assertEqual(archived["findingIds"], ids)
            self.assertEqual(load_state(state)["tasks"][0]["remediationFindingIds"], ids)
            start_task(state, **common("start2"))
            Path("src/file0.py").write_text("value = 2\nassert value == 2\n")
            rc, snapshot = _run_cli(["workflow", "task-snapshot", *opts])
            self.assertEqual(rc, 0, snapshot)
            result = _fresh_result(root, state, attempt=2)
            result["taskPacketHash"] = first["taskPacketHash"]
            result_path = "work/WS-01/attempt-2/task-result.json"
            write_json_create(root / result_path, result)
            commit_task_result(state, result_path=result_path, **common("result2"))
            current = load_state(state)
            if shared:
                for receipt in Path("work/shared").glob("*.json"):
                    receipt.unlink()
            _write_receipts(
                root, current, current["tasks"][0], snapshot, evidence_dir="work/shared" if shared else "work/attempt-2"
            )
            second = _review(attempt=2, result_hash=canonical_digest(result), plan_digest=current["planDigest"])
            second.update(
                taskPacketHash=result["taskPacketHash"], reviewId="review-2", acceptanceChecks=first["acceptanceChecks"]
            )
            name = review.replace("attempt-1", "attempt-2")
            write_json_create(root / name, second)
            command = [arg.replace("attempt-1", "attempt-2") for arg in command]
            command[-1] = "work/audit2.json"
            if not shared:
                incomplete = command.copy()
                incomplete[-1] = "work/incomplete.json"
                incomplete.remove("work/attempt-2/EV-01.json")
                incomplete.remove("--evidence")
                rc, missing = _run_cli(incomplete)
                self.assertEqual(rc, 0, missing)
                self.assertEqual(missing["status"], "FAIL")
                self.assertIn("EV-01", missing["evidence"]["missingEvidenceIds"])
                Path(incomplete[-1]).unlink()
            rc, report = _run_cli(command)
            self.assertEqual(rc, 0, report)
            if shared:
                self.assertEqual(report["status"], "FAIL", report["blockers"])
                self.assertIn("archived-artifact-changed", {b["code"] for b in report["blockers"]})
                return
            self.assertEqual(report["status"], "PASS", report["blockers"])
            archived = {
                e["path"] for e in report["ownership"]["report"]["entries"] if e["category"] == "runtime-artifact"
            }
            self.assertTrue({p.as_posix() for p in history} <= archived)
            before = state.read_bytes(), Path("events.jsonl").read_bytes()
            for path, raw in history.items():
                with self.subTest(path=path):
                    path.write_bytes(raw + b" ")
                    rc, response = apply(name, command[-1])
                    path.write_bytes(raw)
                    self.assertEqual(rc, 2, response)
                    self.assertEqual(before, (state.read_bytes(), Path("events.jsonl").read_bytes()))
            rc, response = apply(name, command[-1])
            self.assertEqual(rc, 0, response)
            self.assertEqual(load_state(state)["tasks"][0]["status"], "ACCEPTED")
            self.assertEqual(history, {p: p.read_bytes() for p in history})
            self._check_final_archive(state, command[-1], history)

    def _check_final_archive(self, state, report, history):
        from agent_lifecycle.audit.implementation import build_final_implementation_audit
        from agent_lifecycle.contracts import LifecycleError
        from agent_lifecycle.workflow.implementation_audit_gate import validate_final_task_evidence_reports

        current = load_state(state)
        before = state.read_bytes(), Path("events.jsonl").read_bytes()

        def final():
            return build_final_implementation_audit(
                manifest_path=Path(current["manifestPath"]), state_path=state, report_paths=[report]
            )

        saved = final()
        self.assertEqual(saved["status"], "PASS", saved["blockers"])
        for path, raw in history.items():
            with self.subTest(archive=path):
                try:
                    path.write_bytes(raw + b" ")
                    self.assertEqual(final()["status"], "FAIL")
                    path.unlink()
                    with self.assertRaises(LifecycleError):
                        validate_final_task_evidence_reports(state, current, saved)
                finally:
                    path.write_bytes(raw)
                self.assertEqual(before, (state.read_bytes(), Path("events.jsonl").read_bytes()))
