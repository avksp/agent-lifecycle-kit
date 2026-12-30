"""Exercise a replacement plan with both generations of evidence visible in Git."""

import contextlib
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import canonical_bytes, canonical_digest, write_json_create
from agent_lifecycle.workflow import (
    apply_final_audit_outcome,
    authorize_execution,
    commit_task_result,
    finalize_run,
    start_execution,
    start_task,
)
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow import test_record_rework
from tests.workflow.helpers import _completion_signal, _fresh_result, _review
from tests.workflow.test_authorization import _receipt
from tests.workflow.test_final_audit_outcomes import _final_audit
from tests.workflow.test_plan_ownership import _write_receipts


class SuccessorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.root = Path.cwd()
        test_record_rework.RecordedReworkTests()._record_and_replace(self.root, 4, approval=True, expanded_rework=True)
        self.path = self.root / "run.state.json"
        self.opts = ["--state", str(self.path), "--task", "WS-01"]
        grant = _receipt(load_state(self.path))
        grant["authorizationId"] = "auth-2"
        del grant["receiptDigest"]
        grant["receiptDigest"] = canonical_digest(grant)
        write_json_create(self.root / "grant2.json", grant)
        authorize_execution(self.path, receipt_path="grant2.json", **self.args("grant2"))
        start_execution(self.path, **self.args("run2"))

    def args(self, op):
        state = load_state(self.path)
        return dict(
            operation_id=op,
            expected_revision=state["stateRevision"],
            source_revision=state["sourceRevision"],
            reason="fixture",
        )

    def cli(self, *args):
        code, reply = _run_cli(list(args))
        self.assertEqual(code, 0, reply)
        return reply

    def test_changed_receipts_and_extra_files_block_start(self):
        sources = self.cli("workflow", "task-preflight", *self.opts)["priorReworkSources"]
        before = self.path.read_bytes()
        for name in ("grant.json", "grant2.json", "work/EV-01.json", "work/EV-02.json", "work/extra.json"):
            with self.subTest(name=name):
                path = self.root / name
                raw = path.read_bytes() if path.exists() else None
                path.write_bytes((raw or b"{}") + b" ")
                code, reply = _run_cli(["workflow", "task-preflight", *self.opts])
                self.assertEqual(code, 2, reply)
                self.assertIn("F1", reply["details"]["priorReworkFindingIds"])
                if raw is None:
                    self.assertEqual(reply["details"].get("priorReworkSources"), sources)
                    self.assertEqual([b["path"] for b in reply["details"]["ownership"]["blockers"]], [name])
                self.assertEqual(self.path.read_bytes(), before)
                if raw is None:
                    path.unlink()
                else:
                    path.write_bytes(raw)

    def test_receipts_visible_without_report_and_missing_source_diagnostics(self):
        exclude = self.root / ".git/info/exclude"
        exclude.write_text("/work/audit.json\n")
        before = self.path.read_bytes(), (self.root / "events.jsonl").read_bytes()
        response = self.cli("workflow", "task-preflight", *self.opts)
        self.assertEqual(response["priorReworkSources"]["review"], ["F1", "F2", "F3"])
        receipt = self.root / "work/EV-01.json"
        original = receipt.read_bytes()
        receipt.write_bytes(original + b" ")
        code, refused = _run_cli(["workflow", "task-preflight", *self.opts])
        self.assertEqual(code, 2, refused)
        self.assertEqual(refused["details"]["priorReworkFindingIds"], response["priorReworkFindingIds"])
        receipt.write_bytes(original)
        exclude.write_text("/work/audit.json\n/work/EV-*.json\n")
        (self.root / "work/audit.json").unlink()
        code, reply = _run_cli(["workflow", "task-preflight", *self.opts])
        self.assertEqual(code, 2, reply)
        self.assertEqual(reply["code"], "archived-artifact-missing")
        self.assertEqual(reply["details"]["priorReworkFindingIds"], response["priorReworkFindingIds"])
        self.assertNotIn("priorReworkSources", reply["details"])
        self.assertEqual((self.path.read_bytes(), (self.root / "events.jsonl").read_bytes()), before)

    def test_accept_and_finalize(self):
        preflight = self.cli("workflow", "task-preflight", *self.opts)
        sources = preflight["priorReworkSources"]
        self.assertEqual(sources["review"], ["F1", "F2", "F3"])
        self.assertEqual(sources["unattributed"], [])
        self.assertEqual(len(sources["auditOnly"]), 7)
        start_task(self.path, task_id="WS-01", **self.args("start2"))
        state = load_state(self.path)
        task = state["tasks"][0]
        running = self.cli("workflow", "task-preflight", *self.opts)
        self.assertEqual(running["priorReworkSources"], sources)
        self.assertEqual(running["priorReworkFindingIds"], task["priorReworkFindingIds"])
        snapshot = self.cli("workflow", "task-snapshot", *self.opts)
        self.assertEqual(snapshot["changedFiles"], [f"src/file{i}.py" for i in range(8)])
        result = _fresh_result(self.root, self.path, attempt=1)
        result["taskPacketHash"] = task["packet"]["sha256"]
        rp = "work/revised/WS-01/attempt-1/task-result.json"
        review_path = rp.replace("result", "review")
        write_json_create(self.root / rp, result)
        commit_task_result(self.path, task_id="WS-01", result_path=rp, **self.args("commit2"))
        review = _review(attempt=1, result_hash=canonical_digest(result), plan_digest=state["planDigest"])
        review.update(
            taskPacketHash=result["taskPacketHash"],
            acceptanceChecks=[
                dict(acceptanceId=a, status="PASS", evidenceIds=[e], findingIds=[])
                for a, e in zip(task["acceptanceIds"], task["evidenceIds"], strict=True)
            ],
            findings=[
                dict(id=i, status="closed", severity="HIGH", message="Verified corrected result")
                for i in task["priorReworkFindingIds"]
            ],
        )
        write_json_create(self.root / review_path, review)
        state = load_state(self.path)
        _write_receipts(self.root, state, state["tasks"][0], snapshot, evidence_dir="work/revised")
        audit = "work/revised/audit.json"
        evidence = [item for name in task["evidenceIds"] for item in ("--evidence", f"work/revised/{name}.json")]
        audit_args = [
            "audit",
            "implementation",
            "--manifest",
            state["manifestPath"],
            *self.opts,
            "--result",
            rp,
            "--review",
            review_path,
            *evidence,
        ]
        before = self.path.read_bytes(), (self.root / "events.jsonl").read_bytes()
        original = (self.root / review_path).read_bytes()
        required = task["priorReworkFindingIds"]
        self.assertEqual(len(required), 10)
        self.assertCountEqual(required, sources["review"] + sources["auditOnly"])
        for missing in required:
            with self.subTest(missing=missing):
                incomplete = {**review, "findings": [item for item in review["findings"] if item["id"] != missing]}
                (self.root / review_path).write_bytes(canonical_bytes(incomplete) + b"\n")
                code, refused = _run_cli(audit_args)
                self.assertEqual(code, 0, refused)
                self.assertEqual(refused["status"], "FAIL")
                self.assertIn("prior-rework-unresolved", {b["code"] for b in refused["blockers"]})
                self.assertEqual((self.path.read_bytes(), (self.root / "events.jsonl").read_bytes()), before)
        (self.root / review_path).write_bytes(original)
        report = self.cli(
            *audit_args,
            "--out",
            audit,
        )
        self.assertEqual(report["status"], "PASS", report["blockers"])
        self.cli(
            "workflow",
            "task-review-apply",
            *self.opts,
            "--review",
            review_path,
            "--implementation-audit",
            audit,
            "--expected-revision",
            str(state["stateRevision"]),
            "--operation-id",
            "apply2",
            "--source-revision",
            state["sourceRevision"],
            "--reason",
            "fixture",
        )
        self.finish()

    def finish(self):
        state = load_state(self.path)
        self.assertEqual(state["tasks"][0]["status"], "ACCEPTED")
        report = _final_audit(state, status="PASS", semantic_status="READY_FOR_FINALIZATION", findings=[])
        signal = _completion_signal("PASS")
        signal.update({k: state[k] for k in ("planRevision", "planDigest", "runId", "packageId", "sourceRevision")})
        report["completionSignal"] = signal
        final = "work/revised/final.json"
        write_json_create(self.root / final, report)
        apply_final_audit_outcome(self.path, final_audit_path=final, verdict="ACCEPTED", **self.args("outcome2"))
        finalize_run(self.path, final_audit_path=final, proof_path="work/revised/proof.json", **self.args("finish2"))
        self.assertEqual(load_state(self.path)["phase"], "COMPLETE")
