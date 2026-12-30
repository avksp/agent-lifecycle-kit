"""Exercise task acceptance with real Git observations of adopted plan files."""

import contextlib
import json
import subprocess as sp
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.audit.ownership import build_ownership_report_from_manifest
from agent_lifecycle.compiler.task_packets import compile_task_packets
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, write_json_create
from agent_lifecycle.contracts.canonical import sha256_hex
from agent_lifecycle.freeze import build_plan_lock_v2
from agent_lifecycle.workflow import adopt_plan, commit_task_result, start_execution, start_task
from agent_lifecycle.workflow.audit_evidence import _expected_task_evidence_subject
from agent_lifecycle.workflow.initialization import initialize_workflow_state
from agent_lifecycle.workflow.plan_ownership import classify_controller_files
from agent_lifecycle.workflow.state import load_state
from tests.cli.helpers import _run_cli
from tests.workflow.helpers import _fresh_result, _review
from tests.workflow.test_plan_adoption import _write_authority_bundle


def _descriptor():
    command_digest = canonical_digest("python3 -m unittest")
    descriptor = {
        "schemaVersion": "agent-expected-evidence.v1",
        "kind": "command-observation",
        "scope": "TASK",
        "components": [
            {
                "id": "alk",
                "repositoryPath": "src",
                "configurationPaths": [],
                "oraclePaths": ["src/file0.py"],
                "buildArtifactPath": None,
            }
        ],
        "producerRequirement": "DECLARED",
        "requirements": {
            "commandDigests": [command_digest],
            "caseIds": ["case-1"],
        },
    }
    return descriptor


def _write_receipts(root, state, task, snapshot, *, product=None, descriptor=None, evidence_dir="work"):
    subject = _expected_task_evidence_subject(
        product or root, state, task, task["result"], snapshot, descriptor or _descriptor()
    )
    command_digest = canonical_digest("python3 -m unittest")
    log_path = "src/example.py" if product else "src/file0.py"
    raw = (root / log_path).read_bytes()
    ref = {"path": log_path, "sha256": sha256_hex(raw), "bytes": len(raw)}
    receipt = {
        "schemaVersion": "agent-evidence-receipt.v1",
        "subject": subject,
        "producer": {"actorId": "worker", "sessionId": "session", "guarantee": "DECLARED", "attestation": None},
        "payload": {
            "schemaVersion": "agent-command-observation.v1",
            "platform": {"os": "macos", "architecture": "arm64", "pythonVersion": "3.12"},
            "commands": [
                {
                    "commandDigest": command_digest,
                    "status": "PASS",
                    "exitCode": 0,
                    "stdout": ref,
                    "stderr": ref,
                    "cases": [{"id": "case-1", "status": "PASS", "evidence": ref}],
                }
            ],
        },
    }
    for name in task["evidenceIds"]:
        value = dict(receipt, evidenceId=name, payloadDigest=canonical_digest(receipt["payload"]))
        value["receiptDigest"] = canonical_digest(value)
        write_json_create(root / evidence_dir / f"{name}.json", value)


def _prepare(
    root,
    tracked,
    *,
    typed=False,
    visible_state=None,
    legacy=None,
    restrictions=None,
    before_start=None,
    worker=None,
    approval=False,
    expanded_rework=False,
    signed=False,
    advisory=False,
    dependent=False,
    evidence_dir="work",
    remediation=False,
):
    def git(*args):
        return sp.check_output(["git", *args], cwd=root, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "ALK fixture")
    git("config", "user.email", "test@example.invalid")
    paths = [f"src/file{n}.py" for n in range(8 if expanded_rework else 5)]
    (root / "src").mkdir()
    for path in paths:
        (root / path).write_text("value = 1\n")
    (root / ".gitignore").write_text(
        ("" if visible_state else "/run.state.json\n/events.jsonl\n/work/audit.json\n")
        + ("" if typed or legacy else "/work/EV-01.json\n/work/EV-02.json\n")
        + ("/work/WS-*/EV-*.json\n" if dependent else "")
    )
    git("add", "src", ".gitignore")
    mpath = _write_authority_bundle(
        root,
        kind="integrity-s0",
        task_fields={"writes": paths, "plannedItems": ["REQ-FOUNDATION"], **(restrictions or {})},
    )
    manifest = json.loads(mpath.read_bytes())
    (root / "plans/package/plan.manifest.json").unlink()
    plan = mpath.parent
    for n in range(4):
        doc = plan / f"part{n}.md"
        doc.write_text(f"Fixture section {n}\n")
        manifest["planFiles"].append(doc.relative_to(root).as_posix())
    if dependent:
        manifest["specification"]["tier"] = "S1"
        first = manifest["workstreams"][0]
        manifest["workstreams"].append(
            {
                **first,
                "id": "WS-02",
                "dependsOn": ["WS-01"],
                "writes": ["src/second.py"],
                "artifactPaths": {
                    role: path.replace("WS-01", "WS-02") for role, path in first["artifactPaths"].items()
                },
            }
        )
    if expanded_rework:
        owner = manifest["workstreams"][0]
        for i in range(3, 7):
            ac, ev = f"AC-0{i}", f"EV-0{i}"
            manifest["acceptance"]["criteria"].append({"id": ac, "requirementIds": ["REQ-01"], "evidenceIds": [ev]})
            owner["acceptanceIds"].append(ac)
            owner["evidenceIds"].append(ev)
            manifest["finalAuditGates"].append(f"[{ac}|{ev}] criterion {i}")
    if typed:
        manifest.setdefault("validation", {})["commands"] = ["python3 -m unittest"]
        manifest["acceptance"]["evidence"] = [
            {"id": name, "artifactPath": f"{evidence_dir}/{name}.json", "validation": _descriptor()}
            for name in manifest["workstreams"][0]["evidenceIds"]
        ]
    if legacy:
        owner = manifest["workstreams"][0]
        manifest["acceptance"]["evidence"] = [
            {"id": name, "artifactPath": f"work/{name}.json", "description": "worker log"}
            for name in owner["evidenceIds"]
        ]
        if legacy in {"scoped", "late"}:
            owner["writes"].extend(item["artifactPath"] for item in manifest["acceptance"]["evidence"])
    if remediation:
        manifest.setdefault("orchestration", {}).update(remediationMode="bounded-auto", maxTaskAttempts=2)
    manifest["planFiles"].sort()
    if advisory:
        from tests.contracts.test_operator_signature import policy

        manifest["operatorSignaturePolicy"] = policy("advisory")
    if signed:
        from agent_lifecycle.contracts.operator_signature_schemas import operator_authority_marker
        from tests.contracts.test_operator_signature import envelope, policy

        if signed == "ignored":
            with (root / ".gitignore").open("a") as out:
                out.write("/grant.json\n/grant.json.operator-signature.json\noperator-freeze-signature.json\n")
            git("add", ".gitignore")
        git("commit", "-qm", "signed baseline")
        manifest["baseRevision"] = {"sha": git("rev-parse", "HEAD"), "ref": "HEAD"}
        manifest["operatorSignaturePolicy"] = policy()
        manifest["operatorSignatureAuthority"] = operator_authority_marker(manifest["operatorSignaturePolicy"])
        manifest["packageIntegrity"]["allowedUnlistedFiles"].append("operator-freeze-signature.json")
        write_json_create(plan / "operator-freeze-signature.json", envelope(manifest))
    mpath.write_bytes(canonical_bytes(manifest) + b"\n")
    lock = build_plan_lock_v2(manifest, repository_root=root)
    (plan / "plan.lock.json").write_bytes(canonical_bytes(lock) + b"\n")

    if tracked:
        git("add", str(plan))
    if restrictions:
        (root / "drafts").mkdir()
        (root / "drafts/base.md").write_text("original")
        git("add", "drafts")
    if not signed:
        git("commit", "-qm", "baseline")
    rev = git("rev-parse", "HEAD")
    state = root / "run.state.json"
    initialize_workflow_state(state, run_id="run", package_id="package")
    for dummy in ("index.json", "WS-01.task-packet.json"):
        (root / "plans/package/workflow/task-packets" / dummy).unlink()
    compile_task_packets(mpath, repository_root=root, write=True)

    def common(op):
        return dict(operation_id=op, expected_revision=load_state(state)["stateRevision"], source_revision=rev)

    adopt_plan(
        state,
        manifest_path=mpath,
        start_mode="approval-required" if signed or approval else "auto-after-freeze",
        authorized_by="test",
        reset_tasks=False,
        **common("adopt"),
    )

    if signed or approval:
        from agent_lifecycle.workflow import authorize_execution
        from tests.workflow.test_authorization import _receipt

        current = load_state(state)
        grant = _receipt(current)
        write_json_create(root / "grant.json", grant)
        if signed:
            signature = envelope(current, "authorize", operation_id="grant", subject=grant)
            write_json_create(root / "grant.json.operator-signature.json", signature)
        authorize_execution(state, receipt_path="grant.json", reason="fixture", **common("grant"))
    if signed == "staged":
        git("add", "grant.json", "grant.json.operator-signature.json", str(plan / "operator-freeze-signature.json"))
    if visible_state == 5:
        from agent_lifecycle.workflow.initialization import migrate_workflow_state

        migrate_workflow_state(state, target_schema="agent-workflow-state.v5", **common("storage"))
    start_execution(state, reason="fixture", **common("run"))
    if worker:
        git("worktree", "add", "-q", "--detach", str(worker), rev)
    if before_start:
        before_start(state)
    start_task(state, task_id="WS-01", source_worktree=worker, reason="fixture", **common("start"))
    s = load_state(state)
    task = s["tasks"][0]
    for path in paths:
        ((worker or root) / path).write_text("value = 2\n")
    return state, mpath, paths, rev, task, s, common


def _audit_inputs(
    case,
    root,
    tracked,
    *,
    typed=False,
    signed=False,
    visible_state=None,
    legacy=None,
    evidence_dir="work",
    remediation=False,
    approval=False,
    expanded_rework=False,
    dependent=False,
):
    state, mpath, paths, rev, task, s, common = _prepare(
        root,
        tracked,
        typed=typed,
        visible_state=visible_state,
        legacy=legacy,
        evidence_dir=evidence_dir,
        remediation=remediation,
        dependent=dependent,
        approval=approval,
        expanded_rework=expanded_rework,
        signed=signed,
    )
    if legacy in {"paths", "scoped"}:
        for ev in task["evidenceIds"]:
            path = f"work/{ev}.json"
            write_json_create(
                root / path, dict(evidenceId=ev, taskId="WS-01", sourceRevision=rev, planDigest=s["planDigest"])
            )
            if legacy == "scoped":
                paths.append(path)
    opts = ["--state", str(state), "--task", "WS-01"]
    rc, snapshot = _run_cli(["workflow", "task-snapshot", *opts])
    case.assertEqual(rc, 0, snapshot)
    case.assertEqual(snapshot["changedFiles"], paths)
    if signed:
        case.assertTrue({"grant.json", "grant.json.operator-signature.json"} <= set(snapshot["allChangedFiles"]))
    elif visible_state:
        case.assertTrue({"run.state.json", "events.jsonl"} <= set(snapshot["allChangedFiles"]))
    else:
        case.assertEqual(len(snapshot["allChangedFiles"]), 7 if tracked else 14)
    result = _fresh_result(root, state, attempt=1)
    result["taskPacketHash"] = task["packet"]["sha256"]
    rp = "work/WS-01/attempt-1/task-result.json"
    reviewp = rp.replace("result", "review")
    ap = "work/audit.json"
    write_json_create(root / rp, result)
    commit_task_result(state, task_id="WS-01", result_path=rp, reason="fixture", **common("commit"))
    review = _review(attempt=1, result_hash=canonical_digest(result), plan_digest=s["planDigest"])
    review.update(
        taskPacketHash=result["taskPacketHash"],
        acceptanceChecks=[
            dict(acceptanceId=a, status="PASS", evidenceIds=[e], findingIds=[])
            for a, e in zip(task["acceptanceIds"], task["evidenceIds"], strict=True)
        ],
    )
    write_json_create(root / reviewp, review)
    if typed:
        current = load_state(state)
        evidence_dir = evidence_dir.replace("{attempt}", str(current["tasks"][0]["attempt"]))
        _write_receipts(root, current, current["tasks"][0], snapshot, evidence_dir=evidence_dir)
    evidence = []
    for ev in task["evidenceIds"]:
        path = f"{evidence_dir}/{ev}.json"
        if not typed and legacy not in {"paths", "scoped"}:
            write_json_create(
                root / path, dict(evidenceId=ev, taskId="WS-01", sourceRevision=rev, planDigest=s["planDigest"])
            )
        evidence += ["--evidence", path]
    command = [
        "audit",
        "implementation",
        "--manifest",
        str(mpath),
        *opts,
        "--result",
        rp,
        "--review",
        reviewp,
        *evidence,
        "--out",
        ap,
    ]
    return state, mpath, command, opts, reviewp, ap, rev


def _audit(case, root, tracked, *, typed=False, signed=False, visible_state=None, legacy=None, dependent=False):
    state, mpath, command, opts, reviewp, ap, rev = _audit_inputs(
        case,
        root,
        tracked,
        typed=typed,
        signed=signed,
        visible_state=visible_state,
        legacy=legacy,
        dependent=dependent,
    )
    rc, audit = _run_cli(command)
    case.assertEqual(rc, 0, audit)
    case.assertEqual(audit["status"], "PASS", audit["blockers"])
    entries = audit["ownership"]["report"]["entries"]
    if signed:
        signed_paths = {e["path"]: e["category"] for e in entries}
        case.assertEqual(signed_paths["grant.json"], "runtime-artifact")
        case.assertEqual(signed_paths["grant.json.operator-signature.json"], "runtime-artifact")
        freeze = (mpath.parent / "operator-freeze-signature.json").relative_to(root).as_posix()
        case.assertEqual(signed_paths[freeze], "plan-authority")
    expected = _registered_paths(load_state(state)) | {reviewp}
    if dependent:
        expected.add(load_state(state)["tasks"][1]["packet"]["path"])
    if visible_state:
        expected.update({"run.state.json", "events.jsonl"})
        if visible_state == 5:
            expected.add(load_state(state)["storageMigration"]["backupPath"])
            expected.update(p.relative_to(root).as_posix() for p in root.glob("run.state.json.storage/objects/*.json"))
    if typed:
        expected.update({"work/EV-01.json", "work/EV-02.json"})
    if not signed:
        case.assertEqual({e["path"] for e in entries if e["category"] == "runtime-artifact"}, expected)
        case.assertEqual(audit["ownership"]["report"]["summary"]["byCategory"]["runtime-artifact"], len(expected))
    return (
        state,
        mpath.parent,
        [
            "workflow",
            "task-review-apply",
            *opts,
            "--review",
            reviewp,
            "--implementation-audit",
            ap,
            "--expected-revision",
            str(load_state(state)["stateRevision"]),
            "--operation-id",
            "test-apply",
            "--source-revision",
            rev,
            "--reason",
            "fixture",
        ],
    )


def _registered_paths(state):
    task = state["tasks"][0]
    return {entry["path"] for entry in (state["packetSet"], task["packet"], task["result"])}


class SignedCheckoutTests(unittest.TestCase):
    def test_linked_task_rechecks_controller_grant(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root, worker = parent / "controller", parent / "worker"
        root.mkdir()
        self.enterContext(contextlib.chdir(root))
        signature = root / "grant.json.operator-signature.json"

        def check_refusal(state, operation):
            before = state.read_bytes(), (root / "events.jsonl").read_bytes()
            saved = signature.read_bytes()
            try:
                signature.unlink()
                with self.assertRaises(LifecycleError):
                    operation()
                self.assertEqual(before, (state.read_bytes(), (root / "events.jsonl").read_bytes()))
            finally:
                signature.write_bytes(saved)

        def before_start(path):
            current = load_state(path)

            def launch():
                start_task(
                    path,
                    task_id="WS-01",
                    source_worktree=worker,
                    reason="fixture",
                    operation_id="check",
                    expected_revision=current["stateRevision"],
                    source_revision=current["sourceRevision"],
                )

            check_refusal(path, launch)

        state, _, _, _, task, _, common = _prepare(root, False, signed=True, worker=worker, before_start=before_start)
        from agent_lifecycle.workflow.task_preflight import inspect_task_outputs

        def inspect():
            return inspect_task_outputs(state, "WS-01", extra_paths=[], review_path=None)

        check_refusal(state, inspect)
        self.assertTrue(inspect()["linked"])
        result = _fresh_result(worker, state, attempt=1)
        result["taskPacketHash"] = task["packet"]["sha256"]
        path = "work/WS-01/attempt-1/task-result.json"
        write_json_create(root / path, result)

        def submit():
            commit_task_result(state, task_id="WS-01", result_path=path, reason="fixture", **common("result"))

        check_refusal(state, submit)
        submit()
        self.assertEqual(load_state(state)["tasks"][0]["status"], "VERIFYING")

    def test_signed_controller_paths_in_one_checkout(self):
        for mode in ("visible", "ignored", "staged"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                with contextlib.chdir(root):
                    path, _, cmd = _audit(self, root, False, typed=True, signed=mode)
                    rc, response = _run_cli(cmd)
                    self.assertEqual(rc, 0, response)
                    self.assertEqual(load_state(path)["tasks"][0]["status"], "ACCEPTED")

    def test_signed_paths_cannot_overlap_worker_writes(self):
        for name in ("grant.json", "grant.json.operator-signature.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                with self.assertRaises(LifecycleError) as caught:
                    _prepare(Path.cwd(), False, signed="visible", restrictions={"writes": [name]})
                self.assertEqual(caught.exception.code, "task-snapshot-runtime-overlap")

    def test_current_grant_checked_before_commit(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            path, _, _, _, task, _, common = _prepare(root, False, typed=True, signed="ignored")
            result = _fresh_result(root, path, attempt=1)
            result["taskPacketHash"] = task["packet"]["sha256"]
            name = "work/WS-01/attempt-1/task-result.json"
            write_json_create(root / name, result)
            for artifact in ("grant.json", "grant.json.operator-signature.json"):
                target = root / artifact
                original = target.read_bytes()
                target.write_bytes(original + b" ")
                before = path.read_bytes(), (root / "events.jsonl").read_bytes()
                with self.assertRaises(LifecycleError):
                    commit_task_result(path, task_id="WS-01", result_path=name, reason="test", **common("commit"))
                self.assertEqual(before, (path.read_bytes(), (root / "events.jsonl").read_bytes()))
                target.write_bytes(original)

    def test_missing_signed_pair_stops_start_and_audit(self):
        def remove_pair(path):
            for name in ("grant.json", "grant.json.operator-signature.json"):
                (path.parent / name).unlink()
            self.before = path.read_bytes(), (path.parent / "events.jsonl").read_bytes()

        for mode in ("visible", "ignored"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                root = Path.cwd()
                with self.assertRaises(LifecycleError):
                    _prepare(root, False, signed=mode, before_start=remove_pair)
                self.assertEqual(
                    self.before, ((root / "run.state.json").read_bytes(), (root / "events.jsonl").read_bytes())
                )
            with self.subTest(audit=mode), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                root = Path.cwd()
                path, _, command, *_ = _audit_inputs(self, root, False, typed=True, signed=mode)
                remove_pair(path)
                rc, report = _run_cli(command)
                self.assertEqual(rc, 0, report)
                self.assertEqual(report["status"], "FAIL")
                self.assertEqual(self.before, (path.read_bytes(), (root / "events.jsonl").read_bytes()))

    def test_signed_files_rechecked_on_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            path, plan, cmd = _audit(self, root, False, signed=True, typed=True)
            before = path.read_bytes(), (root / "events.jsonl").read_bytes()
            for target in (
                root / "grant.json",
                root / "grant.json.operator-signature.json",
                plan / "operator-freeze-signature.json",
                root / "events.jsonl",
            ):
                original = target.read_bytes()
                target.write_bytes(original[:-1] if target.name == "events.jsonl" else original + b" ")
                changed = path.read_bytes(), (root / "events.jsonl").read_bytes()
                self.assertEqual(_run_cli(cmd)[0], 2, target.name)
                self.assertEqual(changed, (path.read_bytes(), (root / "events.jsonl").read_bytes()))
                target.write_bytes(original)
            self.assertEqual(before, (path.read_bytes(), (root / "events.jsonl").read_bytes()))
            self.assertEqual(_run_cli(cmd)[0], 0)

    def test_signed_checkout_rejects_neighbor_and_changed_inputs_before_start(self):
        for name in ("foreign.operator-signature.json", "grant.json", "grant.json.operator-signature.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                root = Path.cwd()

                def change(path, root=root, name=name):
                    with (root / name).open("ab") as out:
                        out.write(b" ")
                    self.before = path.read_bytes(), (root / "events.jsonl").read_bytes()

                with self.assertRaises(LifecycleError):
                    _prepare(root, False, signed="visible", before_start=change)
                self.assertEqual(
                    self.before, ((root / "run.state.json").read_bytes(), (root / "events.jsonl").read_bytes())
                )


class PlanOwnershipTest(unittest.TestCase):
    def test_windows_scope_comparisons_hold_one_parent_per_path(self):
        from unittest.mock import patch

        from agent_lifecycle.contracts import ownership_paths as paths
        from agent_lifecycle.workflow.plan_ownership import _path_ownership

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            scopes = {"forbidden": [f"other{i}" for i in range(100)], "task": ["src"]}
            name = "src/file.py"
            with patch.object(paths, "_WINDOWS", False):
                expected = _path_ownership(name, scopes, root)
            self.assertEqual(expected["category"], "task")
            with (
                patch.object(paths, "_WINDOWS", True),
                patch.object(paths, "_parent", wraps=paths._parent) as opened,
                patch.object(paths, "_filesystem_identity", wraps=paths._filesystem_identity) as leaf,
            ):
                for count in (1, 2):
                    self.assertEqual(_path_ownership(name, scopes, root), expected)
                    self.assertEqual(opened.call_count, count)
                    self.assertEqual(leaf.call_count, 200 * count)
                scopes["forbidden"].append("src")
                self.assertEqual(_path_ownership(name, scopes, root)["category"], "forbidden")

    def test_typed_receipt_path_matches_current_attempt_only(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            _, _, command, *_ = _audit_inputs(
                self, Path.cwd(), False, typed=True, evidence_dir="work/attempt-{attempt}"
            )
            rc, audit = _run_cli(command)
            self.assertEqual(rc, 0, audit)
            self.assertEqual(audit["status"], "PASS", audit["blockers"])
            old = Path("work/attempt-1/EV-01.json")
            other = Path("work/attempt-2/EV-01.json")
            other.parent.mkdir()
            old.rename(other)
            command[command.index(old.as_posix())] = other.as_posix()
            command[-1] = "work/separate-audit.json"
            rc, audit = _run_cli(command)
            self.assertEqual(rc, 0, audit)
            self.assertEqual(audit["status"], "FAIL")
            self.assertIn("evidence-contract-invalid", {b["code"] for b in audit["blockers"]})

    def test_only_current_typed_receipts_can_be_controller_owned(self):
        for typed in (False, True):
            with self.subTest(typed=typed), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                _, _, command, *_ = _audit_inputs(self, Path.cwd(), False, typed=typed)
                path = Path("work/EV-01.json")
                if typed:
                    value = json.loads(path.read_bytes())
                    value["subject"]["taskBindings"][0]["attempt"] += 1
                    value.pop("receiptDigest")
                    value["receiptDigest"] = canonical_digest(value)
                    path.write_bytes(canonical_bytes(value) + b"\n")
                else:
                    sp.run(["git", "add", "-f", path.as_posix()], check=True)
                rc, audit = _run_cli(command)
                self.assertEqual(rc, 0, audit)
                self.assertEqual(audit["status"], "FAIL")
                entries = audit["ownership"]["report"]["entries"]
                self.assertIn(path.as_posix(), {e["path"] for e in entries if e["category"] == "unowned"})
                if typed:
                    self.assertIn("evidence-receipt-invalid", {b["code"] for b in audit["blockers"]})

    def test_accepted_predecessor_receipts_rechecked_before_start(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            state, _, command = _audit(self, Path.cwd(), False, typed=True, visible_state=4, dependent=True)
            rc, response = _run_cli(command)
            self.assertEqual(rc, 0, response)
            opts = ["workflow", "task-preflight", "--state", str(state), "--task", "WS-02"]
            before = state.read_bytes(), Path("events.jsonl").read_bytes()
            rc, response = _run_cli(opts)
            self.assertEqual(rc, 0, response)
            Path(".git/info/exclude").write_text("/work/audit.json\n/work/WS-01/attempt-1/\n")
            rc, response = _run_cli(opts)
            self.assertEqual(rc, 0, response)
            receipt = Path("work/EV-01.json")
            raw = receipt.read_bytes()
            receipt.write_bytes(raw + b" ")
            rc, response = _run_cli(opts)
            self.assertNotEqual(rc, 0, response)
            self.assertEqual((state.read_bytes(), Path("events.jsonl").read_bytes()), before)
            receipt.write_bytes(raw)
            current = load_state(state)
            start_task(
                state,
                task_id="WS-02",
                operation_id="start-next",
                expected_revision=current["stateRevision"],
                source_revision=current["sourceRevision"],
                reason="fixture",
            )
            self.assertEqual(load_state(state)["tasks"][1]["status"], "RUNNING")

    def test_typed_receipts_rechecked_before_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            state, _, command = _audit(self, Path.cwd(), False, typed=True)
            before = state.read_bytes(), Path("events.jsonl").read_bytes()
            path = Path("work/EV-01.json")
            raw = path.read_bytes()
            path.write_bytes(Path("work/EV-02.json").read_bytes())
            rc, response = _run_cli(command)
            self.assertNotEqual(rc, 0, response)
            self.assertEqual((state.read_bytes(), Path("events.jsonl").read_bytes()), before)
            path.write_bytes(raw)
            rc, response = _run_cli(command)
            self.assertEqual(rc, 0, response)
            entries = load_state(state)["tasks"][0]["ownershipReceipt"]["entries"]
            owned = {e["path"] for e in entries if e["category"] == "runtime-artifact"}
            self.assertTrue({"work/EV-01.json", "work/EV-02.json"} <= owned)

    def test_frozen_files_are_controller_owned(self):
        for tracked in (True, False):
            with self.subTest(tracked=tracked), tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
                state, plan, command = _audit(self, Path.cwd(), tracked)
                rc, response = _run_cli(command)
                self.assertEqual(rc, 0, response)
                current = load_state(state)
                self.assertEqual(current["phase"], "FINAL_AUDIT")
                task = current["tasks"][0]
                entries = task["ownershipReceipt"]["entries"]
                self.assertEqual([e["path"] for e in entries if e["category"] == "task-owned"], task["writes"])
                self.assertEqual(
                    {e["path"] for e in entries if e["category"] == "runtime-artifact"},
                    _registered_paths(current) | {task["review"]["path"]},
                )
                expected = (
                    set() if tracked else {p.relative_to(Path.cwd()).as_posix() for p in plan.rglob("*") if p.is_file()}
                )
                self.assertEqual({e["path"] for e in entries if e["category"] == "plan-authority"}, expected)

    def test_invalid_or_unregistered_files_block_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            state, plan, command = _audit(self, Path.cwd(), False)
            journal = Path("events.jsonl")
            before = state.read_bytes(), journal.read_bytes()
            for path in (
                plan / "part0.md",
                plan / "plan.lock.json",
                plan / "plan.manifest.json",
                plan / "extra.txt",
                Path("src/file5.py"),
            ):
                with self.subTest(path=path):
                    old = path.read_bytes() if path.exists() else None
                    path.write_bytes((old or b"") + b" ")
                    rc, response = _run_cli(command)
                    self.assertNotEqual(rc, 0, response)
                    self.assertEqual((state.read_bytes(), journal.read_bytes()), before)
                    if old is None:
                        path.unlink()
                    else:
                        path.write_bytes(old)
            doc = plan / "part0.md"
            doc.unlink()
            try:
                doc.symlink_to("part1.md")
            except OSError as exc:
                self.skipTest(str(exc))
            rc, response = _run_cli(command)
            self.assertNotEqual(rc, 0, response)
            self.assertEqual((state.read_bytes(), journal.read_bytes()), before)

    def test_runtime_files_are_rechecked_at_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            state, _, command = _audit(self, Path.cwd(), False)
            journal = Path("events.jsonl")
            before = state.read_bytes(), journal.read_bytes()
            for name in sorted(_registered_paths(load_state(state)) | {command[command.index("--review") + 1]}):
                with self.subTest(path=name):
                    path = Path(name)
                    original = path.read_bytes()
                    path.write_bytes(original + b" ")
                    rc, response = _run_cli(command)
                    self.assertNotEqual(rc, 0, response)
                    self.assertEqual((state.read_bytes(), journal.read_bytes()), before)
                    path.write_bytes(original)
            extra = Path("work/WS-01/attempt-1/other.json")
            extra.write_bytes(b"{}\n")
            rc, response = _run_cli(command)
            self.assertEqual(response.get("code"), "task-ownership-violation", response)
            self.assertEqual((state.read_bytes(), journal.read_bytes()), before)

    def test_runtime_binding_does_not_override_path_policy(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            state, _, _ = _audit(self, root, False)
            current = load_state(state)
            task = current["tasks"][0]
            entries = [
                {"path": current["packetSet"]["path"], "category": "forbidden"},
                {"path": task["packet"]["path"], "category": "read-only"},
                {"path": task["result"]["path"], "category": "unowned"},
            ]
            classify_controller_files(root, current, dict(task, result=None), entries)
            for value in (None, 7, ""):
                incomplete = dict(current, packetSet=dict(current["packetSet"], planLockSha256=value))
                classify_controller_files(root, incomplete, task, entries)
                self.assertEqual(entries[-1]["category"], "unowned")
            with self.assertRaises(LifecycleError) as caught:
                classify_controller_files(root, current, dict(task, attempt=2), entries)
            self.assertEqual(caught.exception.code, "runtime-binding-mismatch")
            self.assertEqual(entries[-1]["category"], "unowned")
            classify_controller_files(root, current, task, entries)
            self.assertEqual([e["category"] for e in entries], ["forbidden", "read-only", "runtime-artifact"])

    def test_audit_preserves_observations_on_inconsistent_inputs(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            state, mpath, command, _, _, ap, _ = _audit_inputs(self, Path.cwd(), False)
            current = load_state(state)

            def blocked(args):
                rc, report = _run_cli(args)
                self.assertEqual(rc, 0, report)
                self.assertEqual(report["status"], "FAIL", report)
                Path(ap).unlink()
                return report

            review = Path(command[command.index("--review") + 1])
            other_review = review.with_name("other-review.json")
            original = review.read_bytes()
            other_review.write_bytes(original)
            other = command.copy()
            other[other.index("--review") + 1] = other_review.as_posix()
            report = blocked(other)
            self.assertIn("runtime-binding-mismatch", {f["code"] for f in report["blockers"]})
            other_review.unlink()

            wrong = json.loads(original)
            wrong["attempt"] += 1
            review.write_bytes(canonical_bytes(wrong) + b"\n")
            report = blocked(command)
            unowned = {e["path"] for e in report["ownership"]["report"]["entries"] if e["category"] == "unowned"}
            self.assertIn(review.as_posix(), unowned)
            review.write_bytes(original)

            extra = mpath.parent / "reviews" / "extra.json"
            extra.write_bytes(b"{}\n")
            report = blocked(command)
            observed = {entry["path"]: entry["category"] for entry in report["ownership"]["report"]["entries"]}
            self.assertEqual(observed[extra.relative_to(Path.cwd()).as_posix()], "unowned")
            extra.unlink()

            path = mpath.parent / "part0.md"
            raw = path.read_bytes()
            path.write_bytes(raw + b" ")
            blocked(command)
            path.write_bytes(raw)

            alternate = Path("work/alternate.json")
            alternate.write_bytes(Path(current["tasks"][0]["result"]["path"]).read_bytes())
            other = command.copy()
            other[other.index("--result") + 1] = alternate.as_posix()
            report = blocked(other)
            self.assertIn("audit-result-identity-mismatch", {f["code"] for f in report["blockers"]})
            self.assertIn(alternate.as_posix(), report["result"]["changedFiles"])
            alternate.unlink()

            Path("src/file0.py").write_text("value = 3\n")
            report = blocked(command)
            self.assertIn("ownership-verification-incomplete", {f["code"] for f in report["blockers"]})
            self.assertTrue(_registered_paths(current).issubset(report["result"]["changedFiles"]))

    def test_managed_plan_restrictions_precede_controller_classification(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            _, mpath, _, _, _, _, _ = _prepare(root, False)
            manifest = json.loads(mpath.read_bytes())
            paths = [(mpath.parent / f"part{n}.md").relative_to(root).as_posix() for n in range(2)]
            manifest.update(forbiddenWrites=[paths[0]], readOnly=[paths[1]])
            report = build_ownership_report_from_manifest(
                manifest, paths, manifest_path=mpath, repository_root=root, managed=True
            )
            self.assertEqual([e["category"] for e in report["entries"]], ["forbidden", "read-only"])
