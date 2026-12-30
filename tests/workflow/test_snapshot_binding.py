"""Regression coverage for read-only snapshot admission."""

import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.workflow import start_task
from tests.cli.helpers import _run_cli
from tests.workflow.helpers import (
    _bind_managed_git_fixture,
    _initialize_managed_git_state,
    _write_canonical_fixture,
    _write_state,
)


class SnapshotBindingTests(unittest.TestCase):
    def _running(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = _write_state(root, phase="RUNNING")
        revision = _initialize_managed_git_state(root, path)
        start_task(
            path,
            task_id="WS-01",
            operation_id="start",
            expected_revision=1,
            source_revision=revision,
            reason="snapshot fixture",
        )
        return root, path

    def test_pending_result_visibility_requires_current_content_and_exact_state(self) -> None:
        import subprocess

        from agent_lifecycle.contracts import LifecycleError
        from agent_lifecycle.workflow.artifact_builders import build_authored_artifact
        from agent_lifecycle.workflow.artifacts import artifact_path
        from agent_lifecycle.workflow.reviews import build_current_task_change_set
        from tests.workflow.helpers import _fresh_result

        root, path = self._running()
        state = json.loads(path.read_bytes())
        task = state["tasks"][0]
        name = artifact_path(task, "result", task["attempt"])
        target = root / name
        source = root / "src/example.py"
        source.write_bytes(b"one")
        result = _fresh_result(root, path, attempt=task["attempt"])
        args = {"kind": "task-result", "task_id": task["id"]}
        authored = build_authored_artifact(result, state_path=path, **args)
        self.assertEqual(authored, result)
        for options, expected in (
            ({"state": state, "repository_root": root}, "task-snapshot-state-path-required"),
            ({"state": {**state, "stateRevision": 9}, "state_path": path}, "task-snapshot-authority-mismatch"),
            ({"state_path": path, "repository_root": root.parent}, "task-snapshot-authority-mismatch"),
        ):
            with self.subTest(expected=expected), self.assertRaises(LifecycleError) as error:
                build_authored_artifact(result, **options, **args)
            self.assertEqual(error.exception.code, expected)

        target.parent.mkdir(parents=True, exist_ok=True)
        _write_canonical_fixture(target, result)
        original = target.read_bytes()
        journal = root / state["eventLog"]
        before = path.read_bytes(), journal.read_bytes()

        def visible():
            return build_current_task_change_set(path, task_id=task["id"])["allChangedFiles"]

        self.assertEqual(visible(), ["src/example.py"])
        source.write_bytes(b"two")
        self.assertIn(name, visible())
        source.write_bytes(b"one")
        target.write_bytes(original + b" ")
        self.assertIn(name, visible())
        for field, value in (("attempt", 2), ("taskPacketHash", "9" * 64), ("actor", ""), ("itemOutcomes", [])):
            with self.subTest(field=field):
                _write_canonical_fixture(target, {**result, field: value})
                self.assertIn(name, visible())
        target.write_bytes(original)
        ignore = root / ".gitignore"
        rules = ignore.read_bytes()
        ignore.write_bytes(
            b"".join(line for line in rules.splitlines(keepends=True) if line.rstrip(b"\r\n") != b"work/")
        )
        self.assertIn(name, visible())
        ignore.write_bytes(rules)
        subprocess.run(["git", "add", "-f", "--", name], cwd=root, check=True)
        self.assertIn(name, visible())
        self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))

    def test_pending_result_change_detected_even_between_two_invalid_files(self) -> None:
        from unittest.mock import patch

        from agent_lifecycle.changesets import snapshot
        from agent_lifecycle.workflow.artifacts import artifact_path

        root, path = self._running()
        state = json.loads(path.read_bytes())
        target = root / artifact_path(state["tasks"][0], "result", 1)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"bad")
        capture = snapshot.capture_selected_task_change_set

        def change(*args, **kwargs):
            value = capture(*args, **kwargs)
            target.write_bytes(b"new")
            return value

        before = path.read_bytes(), (root / state["eventLog"]).read_bytes()
        with patch.object(snapshot, "capture_selected_task_change_set", change):
            code, payload = _run_cli(["workflow", "task-snapshot", "--state", str(path), "--task", "WS-01"])
        self.assertEqual((code, payload.get("code")), (2, "task-snapshot-runtime-changed"))
        self.assertEqual(before, (path.read_bytes(), (root / state["eventLog"]).read_bytes()))

    def test_snapshot_proofs_use_only_the_bytes_verified_by_each_reader(self) -> None:
        import hashlib
        from unittest.mock import patch

        from agent_lifecycle.contracts.paths import read_stable_repository_file
        from agent_lifecycle.workflow.plan_ownership import verified_snapshot_paths

        root, path = self._running()
        state = json.loads(path.read_bytes())
        names = {state["manifestPath"], state["eventLog"]}
        expected = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in names}
        reads = []

        def read(base, name, **kwargs):
            if name in names:
                reads.append(name)
            return read_stable_repository_file(base, name, **kwargs)

        with patch("agent_lifecycle.workflow.plan_ownership.read_stable_repository_file", read):
            proofs = verified_snapshot_paths(root, path, state, names)
        self.assertEqual(proofs, expected)
        self.assertEqual(reads, [state["manifestPath"]])

    def test_running_snapshot_only_subtracts_proven_ignored_files(self) -> None:
        import subprocess

        from agent_lifecycle.workflow.reviews import build_current_task_change_set

        root, path = self._running()
        state = json.loads(path.read_bytes())
        _bind_packets(root, state)
        index = state["packetSet"]["path"]
        record = state["tasks"][0]["packet"]
        for key in ("path", "bytes", "sha256"):
            del state["packetSet"][key]
        state["tasks"][0]["packet"] = {"sha256": record["sha256"]}
        _write_canonical_fixture(path, state)
        journal = root / state["eventLog"]
        before = path.read_bytes(), journal.read_bytes()
        baseline = build_current_task_change_set(path, task_id="WS-01")
        self.assertEqual(baseline["allChangedFiles"], [])
        note = "work/workflow/task-packets/note.txt"
        (root / note).write_text("product", encoding="utf-8")
        snapshot = build_current_task_change_set(path, task_id="WS-01")
        self.assertEqual(snapshot["allChangedFiles"], [note])
        self.assertEqual(snapshot["repositoryChangedFileCount"], 1)
        self.assertEqual(snapshot["claim"], baseline["claim"])
        tracked = [state["manifestPath"], path.name, journal.name]
        subprocess.run(["git", "add", "-f", "--", *tracked], cwd=root, check=True)
        observed = build_current_task_change_set(path, task_id="WS-01")
        self.assertEqual(observed["allChangedFiles"], sorted([note, *tracked]))
        for name in (index, record["path"]):
            with self.subTest(name=name):
                original = (root / name).read_bytes()
                (root / name).write_bytes(b"{}\n")
                changed = build_current_task_change_set(path, task_id="WS-01")
                self.assertIn(name, changed["allChangedFiles"])
                (root / name).write_bytes(original)
        self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))

    def test_running_snapshot_rechecks_ignored_proofs_during_capture(self) -> None:
        from unittest.mock import patch

        from agent_lifecycle.changesets import snapshot

        root, path = self._running()
        state = json.loads(path.read_bytes())
        _bind_packets(root, state)
        _write_canonical_fixture(path, state)
        before = path.read_bytes(), (root / state["eventLog"]).read_bytes()
        capture = snapshot.capture_selected_task_change_set

        def change(*args, **kwargs):
            value = capture(*args, **kwargs)
            (root / state["packetSet"]["path"]).write_bytes(b"{}\n")
            return value

        with patch.object(snapshot, "capture_selected_task_change_set", change):
            code, payload = _run_cli(["workflow", "task-snapshot", "--state", str(path), "--task", "WS-01"])
        self.assertEqual((code, payload.get("code")), (2, "task-snapshot-runtime-changed"))
        self.assertEqual(before, (path.read_bytes(), (root / state["eventLog"]).read_bytes()))

    def test_ignored_product_is_bound_at_snapshot_review_and_audit(self) -> None:
        from agent_lifecycle.audit.implementation import _validate_result_with_snapshot
        from agent_lifecycle.changesets import capture_task_change_set
        from agent_lifecycle.contracts import LifecycleError
        from agent_lifecycle.workflow.implementation_audit_gate import _historical_product
        from agent_lifecycle.workflow.reviews import build_current_task_change_set, validate_task_result
        from tests.workflow.helpers import _fresh_result

        root, path = self._running()
        state = json.loads(path.read_bytes())
        task = state["tasks"][0]
        journal = root / state["eventLog"]
        before = path.read_bytes(), journal.read_bytes()
        (root / "src/.gitignore").write_text("product.txt\n", encoding="utf-8")
        product = root / "src/product.txt"
        product.write_text("one", encoding="utf-8")
        legacy = capture_task_change_set(root, baseline=state["sourceRevision"], write_paths=task["writes"])
        self.assertNotIn("src/product.txt", legacy["changedFiles"])
        snapshot = build_current_task_change_set(path, task_id=task["id"])
        self.assertEqual(snapshot["changedFiles"], ["src/.gitignore", "src/product.txt"])
        result = _fresh_result(root, path, attempt=task["attempt"])
        result["changedFiles"] = result["itemOutcomes"][0]["changedFiles"] = snapshot["changedFiles"]
        result["changeSet"] = snapshot["claim"]
        identity = {"sha256": "1" * 64}
        evidence = []
        _validate_result_with_snapshot(state, task, result, identity, root, evidence)
        review = validate_task_result(state, task, result, identity, repository_root=root)
        self.assertEqual(review, evidence[0])
        self.assertEqual(review["snapshotHash"], snapshot["snapshotHash"])
        task["evidenceIds"] = []
        self.assertEqual(_historical_product(path, state, task, state, task, result, []), review)
        product.write_text("two", encoding="utf-8")
        with self.assertRaises(LifecycleError) as error:
            validate_task_result(state, task, result, identity, repository_root=root)
        self.assertEqual(error.exception.code, "task-result-stale-snapshot")
        self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))

    def test_adopted_inventory_is_required_by_every_managed_product_consumer(self) -> None:
        from unittest.mock import patch

        from agent_lifecycle.audit.implementation import _validate_result_with_snapshot
        from agent_lifecycle.contracts import LifecycleError
        from agent_lifecycle.workflow.implementation_audit_gate import _historical_product
        from agent_lifecycle.workflow.reviews import build_current_task_change_set, validate_task_result
        from tests.workflow.helpers import _fresh_result

        root, path = self._running()
        state = json.loads(path.read_bytes())
        next(iter(state["operationLedger"].values()))["eventType"] = "plan-adopted"
        task = state["tasks"][0]
        task["evidenceIds"] = []
        _write_canonical_fixture(path, state)
        result = _fresh_result(root, path, attempt=task["attempt"])
        identity = {"sha256": "1" * 64}
        journal = root / state["eventLog"]
        before = path.read_bytes(), journal.read_bytes()
        consumers = {
            "snapshot": lambda: build_current_task_change_set(path, task_id=task["id"]),
            "review": lambda: validate_task_result(state, task, result, identity, repository_root=root),
            "audit": lambda: _validate_result_with_snapshot(state, task, result, identity, root, []),
            "historical": lambda: _historical_product(path, state, task, state, task, result, []),
        }
        with patch("agent_lifecycle.changesets.snapshot.capture_managed_task_change_set") as capture:
            capture.side_effect = AssertionError("product capture before checking the adopted inventory")
            for name, consume in consumers.items():
                with self.subTest(name=name):
                    with self.assertRaises(LifecycleError) as error:
                        consume()
                    self.assertEqual(error.exception.code, "plan-manifest-identity-mismatch")
                    self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))
            capture.assert_not_called()

    def test_managed_capture_refuses_runtime_overlap_and_inventory_drift(self) -> None:
        from unittest.mock import patch

        from agent_lifecycle.changesets import snapshot
        from agent_lifecycle.contracts import LifecycleError
        from agent_lifecycle.workflow.source_worktree import capture_task_product

        root, path = self._running()
        state = json.loads(path.read_bytes())
        task = state["tasks"][0]
        for name in (path.name, state["eventLog"], state["manifestPath"], "work/workflow/task-packets"):
            with self.subTest(name=name), self.assertRaises(LifecycleError) as error:
                capture_task_product(root, state, {**task, "writes": [name]})
            self.assertEqual(error.exception.code, "task-snapshot-runtime-overlap")
        capture = snapshot.capture_selected_task_change_set
        ignored = root / "src/product.txt"
        ignored.write_text("one", encoding="utf-8")
        for kind in ("ordinary", "all"):

            def change(*args, kind=kind, **kwargs):
                result = capture(*args, **kwargs)
                if kind == "ordinary":
                    (root / ".git/info/exclude").write_text("src/product.txt\n", encoding="utf-8")
                else:
                    ignored.unlink()
                return result

            with (
                patch.object(snapshot, "capture_selected_task_change_set", change),
                self.assertRaises(LifecycleError) as error,
            ):
                capture_task_product(root, state, task)
            self.assertEqual(error.exception.code, "task-snapshot-runtime-changed")

    def test_adopted_plan_must_be_complete_before_snapshot_output(self) -> None:
        root, path = self._running()
        original = path.read_bytes()
        journal = root / "events.jsonl"
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "snapshot.json"
        args = ["workflow", "task-snapshot", "--state", str(path), "--task", "WS-01", "--out", str(out)]
        mismatches = {"wrongLock": "plan-lock-identity-mismatch", "wrongManifest": "plan-manifest-identity-mismatch"}
        for case in (
            "light",
            "manifestPath",
            "packetSet",
            "manifestDigest",
            "packetSetHash",
            "planLockSha256",
            *mismatches,
            "full",
        ):
            with self.subTest(case=case):
                state = json.loads(original)
                if case == "full":
                    _bind_packets(root, state)
                elif case in ("manifestPath", "packetSet"):
                    del state[case]
                elif case in mismatches:
                    state["packetSet"]["planLockSha256" if case == "wrongLock" else "manifestDigest"] = "0" * 64
                elif case != "light":
                    state["packetSet"][case] = "invalid"
                _write_canonical_fixture(path, state)
                before = path.read_bytes(), journal.read_bytes()
                code, payload = _run_cli(args)
                self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))
                if case in ("light", "full"):
                    self.assertEqual(code, 0, payload)
                    self.assertTrue(payload["readOnly"])
                    out.unlink()
                else:
                    self.assertEqual(
                        (code, payload.get("code")), (2, mismatches.get(case, "task-snapshot-authority-incomplete"))
                    )
                    self.assertFalse(out.exists())

    def test_frozen_roles_and_packet_records_are_bound_before_output(self) -> None:
        root, path = self._running()
        state = json.loads(path.read_bytes())
        _bind_packets(root, state)
        journal = root / state["eventLog"]
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = ["workflow", "task-snapshot", "--state", str(path), "--task", "WS-01"]
        for case in ("role", "owner", "partial", "packet", "digest", "different", "compact", "record"):
            with self.subTest(case=case):
                output = folder / f"{case}.json"
                current = json.loads(json.dumps(state))
                task = current["tasks"][0]
                if case == "role":
                    del task["artifactPaths"]["review"]
                elif case == "owner":
                    current["tasks"].append({**task, "id": "WS-99"})
                elif case == "partial":
                    del current["packetSet"]["bytes"]
                elif case == "record":
                    task["packet"]["bytes"] += 1
                else:
                    for key in ("path", "bytes", "sha256"):
                        del current["packetSet"][key]
                    if case == "packet":
                        del task["packet"]
                    elif case == "digest":
                        del task["packet"]["sha256"]
                    elif case == "different":
                        task["packet"]["sha256"] = "0" * 64
                    else:
                        task["packet"] = {"sha256": task["packet"]["sha256"]}
                _write_canonical_fixture(path, current)
                before = path.read_bytes(), journal.read_bytes()
                code, payload = _run_cli([*args, "--out", str(output)])
                self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))
                if case == "compact":
                    self.assertEqual(code, 0, payload)
                    output.unlink()
                else:
                    expected = (
                        "task-snapshot-artifact-binding"
                        if case in ("role", "owner")
                        else "task-snapshot-packet-mismatch"
                    )
                    self.assertEqual((code, payload.get("code")), (2, expected))
                    self.assertFalse(output.exists())

    def test_invalid_frozen_metadata_fails_without_snapshot_writes(self) -> None:
        from agent_lifecycle.contracts import canonical_digest

        for case in ("inventory", "gates", "boolean", "zero", "hash"):
            with self.subTest(case=case):
                root, path = self._running()
                state = json.loads(path.read_bytes())
                journal = root / state["eventLog"]
                output = Path(self.enterContext(tempfile.TemporaryDirectory())) / "out.json"
                _bind_packets(root, state)
                expected = "task-snapshot-packet-mismatch"
                if case == "inventory":
                    next(iter(state["operationLedger"].values()))["eventType"] = "plan-adopted"
                    expected = "plan-manifest-identity-mismatch"
                elif case == "gates":
                    manifest = json.loads((root / state["manifestPath"]).read_bytes())
                    manifest["controllerGates"] = []
                    _bind_managed_git_fixture(root, state, manifest)
                    expected = "task-snapshot-artifact-binding"
                else:
                    binding = state["packetSet"]
                    index_path = root / binding["path"]
                    index = json.loads(index_path.read_bytes())
                    record = index["packets"][0]
                    if case == "hash":
                        record["sha256"] = "invalid"
                    else:
                        record["bytes"] = True if case == "boolean" else 0
                    state["tasks"][0]["packet"] = record
                    _write_canonical_fixture(index_path, index)
                    binding.update(sha256=canonical_digest(index), bytes=index_path.stat().st_size)
                _write_canonical_fixture(path, state)
                before = path.read_bytes(), journal.read_bytes()
                code, payload = _run_cli(
                    ["workflow", "task-snapshot", "--state", str(path), "--task", "WS-01", "--out", str(output)]
                )
                self.assertEqual((code, payload.get("code")), (2, expected))
                self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))
                self.assertFalse(output.exists())

    def test_native_adoption_requires_its_index_and_plan_markers(self) -> None:
        from agent_lifecycle.compiler import compile_task_packets
        from agent_lifecycle.contracts import LifecycleError
        from agent_lifecycle.workflow.source_worktree import _check_snapshot_plan
        from tests.workflow.test_plan_adoption import _adopt_authority_bundle, _current_bundle

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = _write_state(root, phase="PLAN_ONLY")
        manifest = _current_bundle(root)
        packets = root / "plans/package/workflow/task-packets"
        for name in ("index.json", "WS-01.task-packet.json"):
            (packets / name).unlink()
        compile_task_packets(manifest, repository_root=root, write=True)
        _adopt_authority_bundle(path, manifest)
        state = json.loads(path.read_bytes())
        journal = root / state["eventLog"]
        before = path.read_bytes(), journal.read_bytes()
        _check_snapshot_plan(root, state, state["tasks"][0])
        for key in ("markers", "index", "bytes"):
            with self.subTest(key=key):
                current = json.loads(before[0])
                if key == "markers":
                    del current["manifestPath"], current["packetSet"]
                elif key == "index":
                    for field in ("path", "bytes", "sha256"):
                        del current["packetSet"][field]
                else:
                    (root / current["tasks"][0]["packet"]["path"]).write_bytes(b"{}\n")
                with self.assertRaises(LifecycleError):
                    _check_snapshot_plan(root, current, current["tasks"][0])
                self.assertEqual(before, (path.read_bytes(), journal.read_bytes()))


def _bind_packets(root, state):
    manifest = json.loads((root / state["manifestPath"]).read_bytes())
    manifest["workstreams"][0]["artifactPaths"] = state["tasks"][0]["artifactPaths"]
    _bind_managed_git_fixture(root, state, manifest)
