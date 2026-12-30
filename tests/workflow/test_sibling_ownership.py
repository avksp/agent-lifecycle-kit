"""Two real task transitions in a disposable adopted plan."""

import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, write_json_create
from agent_lifecycle.workflow import commit_task_result, start_task
from agent_lifecycle.workflow.plan_ownership import classify_controller_files
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow.helpers import _result, _review
from tests.workflow.test_plan_ownership import _prepare


class SiblingOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.root = Path.cwd()
        self.path, self.manifest, _, self.revision, _, _, self.common = _prepare(
            self.root, False, visible_state=4, dependent=True, remediation=True
        )

    def command(self, *args):
        code, doc = _run_cli(list(args))
        self.assertEqual(code, 0, doc)
        return doc

    def finish(self, idx, *, rework=False):
        state = load_state(self.path)
        task = state["tasks"][idx]
        name = task["id"]
        attempt = task["attempt"]
        opts = ["--state", str(self.path), "--task", name]
        snapshot = self.command("workflow", "task-snapshot", *opts)
        result = _result(attempt=attempt)
        result.update(
            taskId=name,
            sourceRevision=self.revision,
            planDigest=state["planDigest"],
            taskPacketHash=task["packet"]["sha256"],
            changedFiles=snapshot["changedFiles"],
            changeSet={
                "schemaVersion": "agent-task-change-set-claim.v1",
                **{
                    key: snapshot[key] for key in ("provider", "baselineSha", "fileSetHash", "diffHash", "snapshotHash")
                },
            },
        )
        result["itemOutcomes"][0]["changedFiles"] = snapshot["changedFiles"]
        rp = f"work/{name}/attempt-{attempt}/task-result.json"
        reviewp = rp.replace("task-result", "task-review")
        ap = f"work/{name}/audit-{attempt}.json"
        write_json_create(self.root / rp, result)
        commit_task_result(
            self.path, task_id=name, result_path=rp, reason="fixture", **self.common(f"commit-{name}-{attempt}")
        )
        review = _review(attempt=attempt, result_hash=canonical_digest(result), plan_digest=state["planDigest"])
        review.update(
            taskId=name,
            reviewId=f"review-{name}-{attempt}",
            taskPacketHash=result["taskPacketHash"],
            acceptanceChecks=[
                dict(acceptanceId=a, status="PASS", evidenceIds=[e], findingIds=[])
                for a, e in zip(task["acceptanceIds"], task["evidenceIds"], strict=True)
            ],
        )
        if rework:
            review.update(verdict="REWORK", findings=[dict(id="F1", status="open", severity="HIGH", message="fix")])
        write_json_create(self.root / reviewp, review)
        evidence = []
        for ev in task["evidenceIds"]:
            path = f"work/{name}/{ev}.json"
            if attempt == 1:
                write_json_create(
                    self.root / path,
                    dict(evidenceId=ev, taskId=name, sourceRevision=self.revision, planDigest=state["planDigest"]),
                )
            evidence += ["--evidence", path]
        audit = self.command(
            "audit",
            "implementation",
            "--manifest",
            str(self.manifest),
            *opts,
            "--result",
            rp,
            "--review",
            reviewp,
            *evidence,
            "--out",
            ap,
        )
        self.assertEqual(audit["verdict"], "REWORK" if rework else "ACCEPTED", audit["blockers"])
        ids = sorted({"F1"} | {f["id"] for f in audit["findings"]}) if rework else []
        self.command(
            "workflow",
            "task-review-apply",
            *(v for key in ids for v in ("--finding-id", key)),
            *opts,
            "--review",
            reviewp,
            "--implementation-audit",
            ap,
            "--expected-revision",
            str(load_state(self.path)["stateRevision"]),
            "--operation-id",
            f"accept-{name}-{attempt}",
            "--source-revision",
            self.revision,
            "--reason",
            "fixture",
        )
        return audit

    def test_two_tasks_retain_verified_evidence(self):
        first = self.finish(0)
        state = load_state(self.path)
        previous, task = state["tasks"]
        self.assertEqual(previous["status"], "ACCEPTED")
        self.assertIn(
            task["packet"]["path"],
            {e["path"] for e in first["ownership"]["report"]["entries"] if e["category"] == "runtime-artifact"},
        )
        start_task(self.path, task_id=task["id"], reason="next", **self.common("next"))
        (self.root / "src/second.py").write_bytes(b"value = 3\n")
        self.finish(1)
        final = load_state(self.path)
        self.assertEqual(final["phase"], "FINAL_AUDIT")
        self.assertEqual([t["status"] for t in final["tasks"]], ["ACCEPTED", "ACCEPTED"])
        registered = {previous[k]["path"] for k in ("packet", "result", "review", "implementationAuditReport")}
        entries = final["tasks"][1]["ownershipReceipt"]["entries"]
        self.assertTrue(registered <= {e["path"] for e in entries if e["category"] == "runtime-artifact"})

    def test_sibling_artifacts_are_not_a_directory_grant(self):
        self.finish(0)
        state = load_state(self.path)
        previous, task = state["tasks"]
        neighbor = "work/WS-01/attempt-1/other.json"
        (self.root / neighbor).write_bytes(b"{}\n")
        entries = [
            {"path": neighbor, "category": "unowned"},
            {"path": previous["review"]["path"], "category": "forbidden"},
        ]
        classify_controller_files(self.root, state, task, entries)
        self.assertEqual([row["category"] for row in entries], ["unowned", "forbidden"])
        for key in ("result", "review", "implementationAuditReport", "packet"):
            with self.subTest(key=key):
                path = previous[key]["path"]
                file = self.root / path
                original = file.read_bytes()
                file.write_bytes(original + b" ")
                entries = [{"path": path, "category": "unowned"}]
                try:
                    if key == "packet":
                        classify_controller_files(self.root, state, task, entries)
                    else:
                        with self.assertRaises(LifecycleError):
                            classify_controller_files(self.root, state, task, entries)
                    self.assertEqual(entries[0]["category"], "unowned")
                finally:
                    file.write_bytes(original)
        for change in ({"status": "VERIFYING"}, {"planCompatibilityReceipt": {"path": "old.json"}}):
            with self.subTest(change=change):
                other = {**state, "tasks": [{**previous, **change}, task]}
                entries = [
                    {"path": previous[key]["path"], "category": "unowned"}
                    for key in ("result", "review", "implementationAuditReport")
                ]
                classify_controller_files(self.root, other, task, entries)
                self.assertTrue(all(row["category"] == "unowned" for row in entries))

        for role, field, value in (
            ("review", "reviewer", "unrelated"),
            ("review", "verdict", "REWORK"),
            ("implementationAuditReport", "attempt", True),
            ("implementationAuditReport", "taskId", task["id"]),
        ):
            with self.subTest(role=role, field=field):
                ref = {**previous[role], field: value}
                other = {**state, "tasks": [{**previous, role: ref}, task]}
                entries = [{"path": ref["path"], "category": "unowned"}]
                with self.assertRaises(LifecycleError) as error:
                    classify_controller_files(self.root, other, task, entries)
                self.assertEqual(error.exception.code, "runtime-binding-mismatch")
                self.assertEqual(entries[0]["category"], "unowned")

    def test_matching_index_cannot_bind_a_sibling_projected_from_another_plan(self):
        state = load_state(self.path)
        task, other = state["tasks"]
        packet = other["packet"]
        path = self.root / packet["path"]
        content = json.loads(path.read_bytes())
        content["plan"]["planDigest"] = "a" * 64
        data = canonical_bytes(content) + b"\n"
        path.write_bytes(data)
        packet.update(sha256=canonical_digest(content), bytes=len(data))
        binding = state["packetSet"]
        index_path = self.root / binding["path"]
        index = json.loads(index_path.read_bytes())
        hashes = {item["id"]: item["packet"]["sha256"] for item in state["tasks"]}
        index["packetSetHash"] = canonical_digest({"packets": hashes})
        for row in index["packets"]:
            if row["taskId"] == other["id"]:
                row.update(packet)
        raw = canonical_bytes(index) + b"\n"
        index_path.write_bytes(raw)
        binding.update(sha256=canonical_digest(index), bytes=len(raw), packetSetHash=index["packetSetHash"])
        entries = [{"path": packet["path"], "category": "unowned"}]
        classify_controller_files(self.root, state, task, entries)
        self.assertEqual(entries[0]["category"], "unowned")

    def test_reworked_predecessor_retains_verified_attempt(self):
        self.finish(0, rework=True)
        start_task(self.path, task_id="WS-01", reason="fix", **self.common("retry"))
        (self.root / "src/file0.py").write_text("value = 3")
        self.finish(0)
        archived = self.root / "work/WS-01/attempt-1/task-result.json"
        raw = archived.read_bytes()
        archived.write_bytes(b"{}")
        before = self.path.read_bytes()
        with self.assertRaises(LifecycleError):
            start_task(self.path, task_id="WS-02", reason="next", **self.common("changed"))
        self.assertEqual(self.path.read_bytes(), before)
        archived.write_bytes(raw)
        start_task(self.path, task_id="WS-02", reason="next", **self.common("next"))
        (self.root / "src/second.py").write_bytes(b"value = 3")
        self.finish(1)
        self.assertEqual(load_state(self.path)["phase"], "FINAL_AUDIT")
