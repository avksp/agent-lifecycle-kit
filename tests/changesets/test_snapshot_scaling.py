"""Count the entire public capture boundary, including delegated Git work."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import tracemalloc
import types
import unittest
from collections import Counter
from contextlib import ExitStack
from itertools import product
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.changesets import snapshot
from agent_lifecycle.changesets.git_io import run_bounded_command
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow.task_transitions import _validate_task_write_scope

BASELINE = "ca4d5c12168c29193db5237b09d6c4b739a7c6d4"
REPOSITORY = Path(__file__).resolve().parents[2]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def _fixture(root: Path, count: int) -> str:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ALK snapshot test")
    (root / "src").mkdir()
    for index in range(count):
        (root / f"src/{index:03}.bin").write_bytes(bytes([index % 256, 0, 255]) * 64)
    _git(root, "add", "src")
    _git(root, "commit", "-qm", "fixture")
    baseline = _git(root, "rev-parse", "HEAD")
    for index in range(count):
        (root / f"src/{index:03}.bin").write_bytes(b"changed\0" + bytes([index % 256]) * 64)
    return baseline


def _measure(module, root: Path, baseline: str) -> tuple[dict, dict]:
    children = []
    original = subprocess.Popen

    def counted(argv, *args, **kwargs):
        children.append(list(argv))
        return original(argv, *args, **kwargs)

    tracemalloc.start()
    started = time.perf_counter()
    try:
        with ExitStack() as launches:
            launches.enter_context(patch.object(subprocess, "Popen", counted))
            if os.name == "nt":
                from agent_lifecycle.changesets.windows_job import WindowsJobProcess

                native_start = WindowsJobProcess.start

                def counted_native(process, argv, *args, **kwargs):
                    children.append(list(argv))
                    return native_start(process, argv, *args, **kwargs)

                launches.enter_context(patch.object(WindowsJobProcess, "start", counted_native))
            try:
                result = module.capture_task_change_set(root, baseline=baseline, write_paths=["src"])
                outcome = {"result": result}
            except LifecycleError as exc:
                outcome = {"errorCode": exc.code}
        elapsed = time.perf_counter() - started
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return outcome, {"gitChildren": len(children), "argv": children, "wallSeconds": elapsed, "peakPythonBytes": peak}


def _historical_module(stack: ExitStack):
    """Isolate all three unchanged-source dependencies, outside measurement."""
    namespace = "agent_lifecycle._release219_reference"
    stack.enter_context(patch.dict(sys.modules, {namespace: types.ModuleType(namespace)}))
    for name in ("git_io", "git", "snapshot"):
        path = f"src/agent_lifecycle/changesets/{name}.py"
        source = subprocess.run(
            ["git", "show", f"{BASELINE}:{path}"], cwd=REPOSITORY, capture_output=True, check=True
        ).stdout
        tree = ast.parse(source, filename=path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in (
                "agent_lifecycle.changesets.git",
                "agent_lifecycle.changesets.git_io",
            ):
                node.module = namespace + "." + node.module.rsplit(".", 1)[1]
        module = types.ModuleType(namespace + "." + name)
        stack.enter_context(patch.dict(sys.modules, {module.__name__: module}))
        exec(compile(tree, path, "exec"), module.__dict__)
    return module


def _run_isolated_comparison(test_id: str) -> int:
    """Require the complete original comparison from one bounded fresh process."""
    child_code = (
        "import os,unittest;os.environ['ALK_SNAPSHOT_PARITY_CHILD']='1';"
        "unittest.main(module=None,verbosity=2)"
    )
    result = run_bounded_command(
        [sys.executable, "-B", "-c", child_code, test_id],
        cwd=REPOSITORY,
        timeout_seconds=300,
        max_stdout_bytes=8 * 1024 * 1024,
        max_stderr_bytes=2 * 1024 * 1024,
    )
    stdout = result.stdout.decode("utf-8", errors="replace")
    sys.stdout.write(stdout)
    sys.stderr.write(result.stderr.decode("utf-8", errors="replace"))
    if result.returncode:
        raise AssertionError(f"Historical comparison child exited {result.returncode}")
    records = [line.removeprefix("SNAPSHOT_COMPARISON=") for line in stdout.splitlines()
               if line.startswith("SNAPSHOT_COMPARISON=")]
    if len(records) != 1:
        raise AssertionError("Expected exactly one complete historical comparison record")
    rows = json.loads(records[0])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise AssertionError("Historical comparison record must contain measurement rows")
    fields = ("files", "failure", "fixtureFiles", "case", "version")
    observed = Counter(tuple(row.get(key) for key in fields) for row in rows)
    expected = Counter((count, None, None, None, None) for count in (2, 20, 60))
    expected.update((None, failure, count, None, None)
                    for failure, count in product(("oversized", "missing-object"), (2, 20, 60)))
    expected[(None, None, None, "rename-and-copy", None)] = 1
    expected.update((None, failure, count, None, version) for failure, count, version in product(
        ("malformed-metadata", "blob-drift", "batch-failure"), (2, 20, 60),
        ("agent_lifecycle._release219_reference.snapshot", snapshot.__name__),
    ))
    if observed != expected:
        raise AssertionError("Historical comparison omitted or duplicated required cases")
    return len(rows)


class SnapshotScalingTests(unittest.TestCase):
    def test_isolated_comparison_rejects_success_without_complete_evidence(self) -> None:
        samples = (
            (0, b""),
            (0, b"SNAPSHOT_COMPARISON=[]\n"),
            (0, b"SNAPSHOT_COMPARISON={}\n"),
            (0, ("SNAPSHOT_COMPARISON=" + json.dumps([{"files": 2}] * 28) + "\n").encode()),
            (0, b"SNAPSHOT_COMPARISON=[]\nSNAPSHOT_COMPARISON=[]\n"),
            (1, b"SNAPSHOT_COMPARISON=[]\n"),
        )
        for code, stdout in samples:
            with (
                self.subTest(code=code, stdout=stdout),
                patch(__name__ + ".run_bounded_command", return_value=subprocess.CompletedProcess([], code, stdout, b"")),
                patch("sys.stdout"),
                patch("sys.stderr"),
                self.assertRaises(AssertionError),
            ):
                _run_isolated_comparison(self.id())

    def test_rename_and_copy_keep_protected_source_in_authoritative_ownership_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _fixture(root, 2)
            (root / "src/000.bin").rename(root / "src/renamed.bin")
            (root / "src/copy.bin").write_bytes((root / "src/001.bin").read_bytes())
            observed, measured = _measure(snapshot, root, base)
            self.assertIn("src/000.bin", observed["result"]["allChangedFiles"])
            self.assertIn("src/renamed.bin", observed["result"]["allChangedFiles"])
            self.assertIn("src/copy.bin", observed["result"]["allChangedFiles"])
            self.assertLessEqual(measured["gitChildren"], 8)
            state = {"manifestPath": "plan.json", "writePolicy": {"readOnly": ["src/000.bin"]}}
            task = {"id": "worker", "writes": ["src/renamed.bin", "src/copy.bin", "src/001.bin"]}
            with self.assertRaises(LifecycleError) as refused:
                _validate_task_write_scope(
                    state,
                    task,
                    observed["result"],
                    changed_files=observed["result"]["allChangedFiles"],
                    repository_root=root,
                )
            self.assertEqual(refused.exception.code, "task-ownership-violation")
            self.assertEqual(refused.exception.details["ownership"]["blockers"][0]["path"], "src/000.bin")

    def test_whole_capture_two_twenty_sixty_files_uses_at_most_eight_children(self) -> None:
        measurements = []
        for count in (2, 20, 60):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base = _fixture(root, count)
                observed, measured = _measure(snapshot, root, base)
                self.assertIn("result", observed)
                self.assertEqual(observed["result"]["changedFileCount"], count)
                self.assertGreater(measured["gitChildren"], 0)
                self.assertLessEqual(measured["gitChildren"], 8)
                measurements.append({"files": count, **measured})
        print("SNAPSHOT_MEASUREMENTS=" + json.dumps(measurements, sort_keys=True))

    @unittest.skipUnless((REPOSITORY / ".git").exists(), "source archive has no historical Git oracle")
    def test_release219_full_result_and_failure_parity_on_same_fixtures(self) -> None:
        probe = subprocess.run(["git", "cat-file", "-e", BASELINE], cwd=REPOSITORY, capture_output=True)
        if probe.returncode:
            self.skipTest("shallow checkout lacks accepted 2.19 source; current capture gate still runs")
        if os.name == "nt" and os.environ.get("ALK_SNAPSHOT_PARITY_CHILD") != "1":
            rows = _run_isolated_comparison(self.id())
            print(f"SNAPSHOT_ISOLATION=complete;measurementRows={rows};comparisons=19")
            return
        measurements = []
        with ExitStack() as stack:
            historical = _historical_module(stack)
            for count in (2, 20, 60):
                with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    base = _fixture(root, count)
                    before, old = _measure(historical, root, base)
                    after, new = _measure(snapshot, root, base)
                    self.assertEqual(after, before)
                    self.assertLessEqual(new["gitChildren"], 8)
                    measurements.append({"files": count, "accepted219": old, "current": new})
            for failure, count in product(("oversized", "missing-object"), (2, 20, 60)):
                with (
                    self.subTest(failure=failure, files=count),
                    tempfile.TemporaryDirectory() as tmp,
                    ExitStack() as limits,
                ):
                    root = Path(tmp)
                    base = _fixture(root, count)
                    if failure == "oversized":
                        for module in (historical, snapshot):
                            limits.enter_context(patch.object(module, "MAX_GIT_OBJECT_BYTES", 100))
                    else:
                        object_id = _git(root, "rev-parse", base + ":src/000.bin")
                        object_path = root / ".git/objects" / object_id[:2] / object_id[2:]
                        object_path.chmod(object_path.stat().st_mode | stat.S_IWRITE)
                        object_path.unlink()
                    before, old = _measure(historical, root, base)
                    after, new = _measure(snapshot, root, base)
                    self.assertIn("errorCode", before)
                    self.assertEqual(after, before)
                    self.assertLessEqual(new["gitChildren"], 8)
                    measurements.append({"failure": failure, "fixtureFiles": count, "accepted219": old, "current": new})
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base = _fixture(root, 2)
                (root / "src/000.bin").rename(root / "src/renamed.bin")
                (root / "src/copy.bin").write_bytes((root / "src/001.bin").read_bytes())
                before, old = _measure(historical, root, base)
                after, new = _measure(snapshot, root, base)
                self.assertEqual(after, before)
                self.assertLessEqual(new["gitChildren"], 8)
                measurements.append({"case": "rename-and-copy", "accepted219": old, "current": new})
            for failure, count in product(("malformed-metadata", "blob-drift", "batch-failure"), (2, 20, 60)):
                with self.subTest(failure=failure, files=count), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    base = _fixture(root, count)
                    outcomes = []
                    for module in (historical, snapshot):
                        original = module._git_bytes
                        original_process = snapshot.BoundedProcess

                        def corrupted(cwd, argv, *, original=original, failure=failure, **kwargs):
                            if failure == "malformed-metadata" and argv[1] == "ls-tree":
                                return b"malformed\0"
                            if failure == "batch-failure" and argv[1:3] == ["cat-file", "blob"]:
                                argv = ["git", "cat-file", "--invalid-option"]
                            data = original(cwd, argv, **kwargs)
                            if failure == "blob-drift" and argv[1:3] == ["cat-file", "blob"]:
                                data = data[:-1]
                            return data

                        def failed_batch(_argv, *, original_process=original_process, **kwargs):
                            return original_process(["git", "cat-file", "--invalid-option"], **kwargs)

                        with ExitStack() as faults:
                            faults.enter_context(patch.object(module, "_git_bytes", corrupted))
                            if module is snapshot and failure == "batch-failure":
                                faults.enter_context(patch.object(module, "BoundedProcess", failed_batch))
                            if module is snapshot and failure == "blob-drift":
                                original_parser = module._parse_baseline_row

                                def drifted(*args, original_parser=original_parser):
                                    name, (mode, oid, size) = original_parser(*args)
                                    return name, (mode, oid, size + 1)

                                faults.enter_context(patch.object(module, "_parse_baseline_row", drifted))
                            outcome, measured = _measure(module, root, base)
                        outcomes.append(outcome)
                        self.assertLessEqual(measured["gitChildren"], 8)
                        measurements.append(
                            {
                                "failure": failure,
                                "fixtureFiles": count,
                                "version": module.__name__,
                                **measured,
                                **outcome,
                            }
                        )
                    self.assertEqual(outcomes[0], outcomes[1])
                    self.assertIn("errorCode", outcomes[0])
        print("SNAPSHOT_COMPARISON=" + json.dumps(measurements, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
