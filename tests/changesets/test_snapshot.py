from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

from agent_lifecycle.changesets import capture_task_change_set, require_current_task_change_set, snapshot
from agent_lifecycle.contracts import LifecycleError


class TaskChangeSetSnapshotTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX link target spelling")
    def test_symlink_snapshot_preserves_exact_target_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "file").write_bytes(b"product")
            identity = root.stat()
            link = root / "link"
            for target in ("./file", "file"):
                link.symlink_to(target)
                entry = snapshot.read_bound_product_entry(
                    root, "link", (identity.st_dev, identity.st_ino), contained_symlinks=True
                )
                self.assertEqual(entry, snapshot._current_entry(root, "link"))
                self.assertEqual(entry["bytes"], len(os.fsencode(target)))
                self.assertEqual(entry["sha256"], hashlib.sha256(os.fsencode(target)).hexdigest())
                link.unlink()

    def test_release_never_excludes_an_ancestor_of_a_write(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _init_repo(root)
        (root / ".git/info/exclude").write_text("out\n", encoding="utf-8")
        (root / "out").write_bytes(b"product")
        visible = snapshot.capture_release_change_set(
            root,
            baseline=_git(root, "rev-parse", "HEAD"),
            write_paths=["out/data"],
            verified_ignored=lambda paths: dict.fromkeys(paths),
        )
        self.assertEqual(visible["changedFiles"], ["out"])

    def test_release_checks_exact_contents_and_controller_proofs(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _init_repo(root)
        baseline = _git(root, "rev-parse", "HEAD")
        (root / ".git/info/exclude").write_text("*.txt\n", encoding="utf-8")
        for name in ("runtime.txt", "other.txt", "src/product.txt", "tracked.txt", "ordinary.py"):
            (root / name).write_bytes(b"one")
        _git(root, "add", "-f", "tracked.txt")

        def proofs(candidates):
            self.assertEqual(candidates, {"other.txt", "runtime.txt"})
            return {"runtime.txt": "verified"}

        def capture(verify=proofs):
            return snapshot.capture_release_change_set(
                root, baseline=baseline, write_paths=["src"], verified_ignored=verify
            )

        expected = ["ordinary.py", "other.txt", "src/product.txt", "tracked.txt"]
        self.assertEqual(capture()["changedFiles"], expected)
        initial = snapshot.capture_selected_task_change_set

        def change(*args, **kwargs):
            result = initial(*args, **kwargs)
            (root / "other.txt").write_bytes(b"two")
            return result

        with (
            patch.object(snapshot, "capture_selected_task_change_set", change),
            self.assertRaises(LifecycleError) as drift,
        ):
            capture()
        self.assertEqual(drift.exception.code, "release-full-validation-tree-race")
        digests = iter(["old", "new"])
        with self.assertRaises(LifecycleError) as drift:
            capture(lambda _: {"runtime.txt": next(digests)})
        self.assertEqual(drift.exception.code, "release-full-validation-tree-race")

    def test_baseline_tree_and_blob_reads_request_isolation_from_bounded_transports(self) -> None:
        root = Path("root")
        baseline = "a" * 40
        object_id = "b" * 40
        path = "src/path with space.py"
        blob = b"abc"
        tree = f"100644 blob {object_id} {len(blob)}\t{path}\0".encode("ascii")
        response = subprocess.CompletedProcess([], 0, stdout=tree)
        with (
            patch.object(snapshot, "run_bounded_command", return_value=response) as bounded,
            patch.object(snapshot, "BoundedProcess") as streaming,
        ):
            transport = streaming.return_value.__enter__.return_value
            transport.stdout.readline.return_value = f"{object_id} blob {len(blob)}\n".encode("ascii")
            transport.stdout.read.side_effect = [blob, b"\n"]
            transport.stdout.read_all.return_value = b""
            transport.wait.return_value = 0

            entries = snapshot.read_baseline_entries(root, baseline, [path])

        bounded.assert_called_once_with(
            ["git", "ls-tree", "-l", "-z", baseline, "--", path],
            cwd=root,
            timeout_seconds=snapshot.GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=8192,
            isolate_git_environment=True,
        )
        streaming.assert_called_once_with(
            ["git", "cat-file", "--batch"],
            cwd=root,
            deadline=ANY,
            max_stdout_bytes=snapshot.MAX_TOTAL_BYTES + 257,
            writable=True,
            isolate_git_environment=True,
        )
        self.assertEqual(
            entries,
            {path: {"kind": "file", "mode": "100644", "sha256": hashlib.sha256(blob).hexdigest(), "bytes": len(blob)}},
        )

    def test_windows_snapshot_reuses_parent_without_dropping_root_identity(self) -> None:
        from agent_lifecycle.contracts import ownership_paths as paths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)
            baseline = _git(root, "rev-parse", "HEAD")
            (root / "src/task.py").write_text("value = 2\n")
            writes = [f"src/other{i}.py" for i in range(52)] + ["src/task.py"]
            args = (root, baseline, writes, ["src/task.py"])
            with patch.object(paths, "_WINDOWS", False):
                expected = snapshot.capture_selected_task_change_set(*args)
            self.assertEqual(expected["changedFiles"], ["src/task.py"])
            with (
                patch.object(paths, "_WINDOWS", True),
                patch.object(paths, "_parent", wraps=paths._parent) as opened,
            ):
                self.assertEqual(snapshot.capture_selected_task_change_set(*args), expected)
                self.assertEqual(opened.call_count, 1)
                stat = root.stat()
                identity = (stat.st_dev, stat.st_ino)
                bound = snapshot.capture_selected_task_change_set(*args, expected_root_identity=identity)
                self.assertEqual(bound, expected)
                with self.assertRaises(LifecycleError):
                    snapshot.capture_selected_task_change_set(
                        *args, expected_root_identity=(stat.st_dev, stat.st_ino + 1)
                    )

    def test_snapshot_scoping_uses_actual_root_case_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            baseline = _git(root, "rev-parse", "HEAD")
            (root / "src/task.py").write_text("value = 2\n")
            insensitive = (root / "src/TASK.py").exists()
            evidence = capture_task_change_set(root, baseline=baseline, write_paths=["src/TASK.py"])
            self.assertEqual(evidence["changedFiles"], ["src/task.py"] if insensitive else [])

    def test_deleted_case_alias_without_filesystem_evidence_blocks_before_scoping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            baseline = _git(root, "rev-parse", "HEAD")
            (root / "src/task.py").unlink()
            with self.assertRaises(LifecycleError) as raised:
                capture_task_change_set(root, baseline=baseline, write_paths=["src/TASK.py"])
            self.assertEqual(raised.exception.code, "filesystem-policy-unavailable")

    def test_nfd_git_name_matches_nfc_authority_without_rewriting_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _git(root, "config", "core.precomposeUnicode", "false")
            baseline = _git(root, "rev-parse", "HEAD")
            name = "src/cafe\u0301.py"
            (root / name).write_bytes(b"value = 2\n")

            evidence = capture_task_change_set(root, baseline=baseline, write_paths=["src/caf\u00e9.py"])

            self.assertEqual(evidence["changedFiles"], [name])
            self.assertEqual(evidence["entries"][0]["path"], name)
            self.assertEqual(evidence["entries"][0]["bytes"], 10)

    def test_collision_outside_write_scope_is_rejected_before_content_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            baseline = _git(root, "rev-parse", "HEAD")
            with (
                patch(
                    "agent_lifecycle.changesets.snapshot.changed_files",
                    return_value=["other/caf\u00e9", "other/cafe\u0301"],
                ),
                patch("agent_lifecycle.changesets.snapshot._current_entry") as read,
                self.assertRaises(LifecycleError) as raised,
            ):
                capture_task_change_set(root, baseline=baseline, write_paths=["src"])
            self.assertEqual(raised.exception.code, "ambiguous-authority-path")
            read.assert_not_called()

    def test_snapshot_is_task_scoped_and_detects_content_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            baseline = _git(root, "rev-parse", "HEAD")
            (root / "src/task.py").write_text("value = 2\n", encoding="utf-8")
            (root / "other.txt").write_text("outside\n", encoding="utf-8")

            evidence = capture_task_change_set(root, baseline=baseline, write_paths=["src"])
            result = {
                "changedFiles": evidence["changedFiles"],
                "changeSet": {
                    "schemaVersion": "agent-task-change-set-claim.v1",
                    **{
                        key: evidence[key]
                        for key in ("provider", "baselineSha", "fileSetHash", "diffHash", "snapshotHash")
                    },
                },
            }
            require_current_task_change_set(result, evidence)
            self.assertEqual(evidence["changedFiles"], ["src/task.py"])
            self.assertEqual(evidence["allChangedFiles"], ["other.txt", "src/task.py"])
            self.assertEqual(evidence["entries"][0]["path"], "src/task.py")
            self.assertEqual(set(evidence["entries"][0]), {"path", "kind", "mode", "sha256", "bytes"})
            self.assertNotIn("content", evidence["entries"][0])

            (root / "src/task.py").write_text("value = 3\n", encoding="utf-8")
            current = capture_task_change_set(root, baseline=baseline, write_paths=["src"])
            with self.assertRaises(LifecycleError) as raised:
                require_current_task_change_set(result, current)
            self.assertEqual(raised.exception.code, "task-result-stale-snapshot")

    def test_snapshot_handles_spaces_with_nul_delimited_git_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            baseline = _git(root, "rev-parse", "HEAD")
            target = root / "src/path with space.py"
            target.write_text("value = 1\n", encoding="utf-8")

            evidence = capture_task_change_set(root, baseline=baseline, write_paths=["src"])

            self.assertEqual(evidence["changedFiles"], ["src/path with space.py"])

    def test_snapshot_limits_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            baseline = _git(root, "rev-parse", "HEAD")
            (root / "src/task.py").write_text("value = 12345\n", encoding="utf-8")
            with (
                patch("agent_lifecycle.changesets.snapshot.MAX_FILE_BYTES", 4),
                self.assertRaises(LifecycleError) as raised,
            ):
                capture_task_change_set(root, baseline=baseline, write_paths=["src"])
            self.assertEqual(raised.exception.code, "repository-input-too-large")

            with (
                patch("agent_lifecycle.changesets.snapshot.MAX_TOTAL_BYTES", 1),
                self.assertRaises(LifecycleError) as raised,
            ):
                capture_task_change_set(root, baseline=baseline, write_paths=["src"])
            self.assertEqual(raised.exception.code, "task-snapshot-byte-limit")

            (root / "src/second.py").write_text("value = 2\n", encoding="utf-8")
            with (
                patch("agent_lifecycle.changesets.snapshot.MAX_CHANGED_FILES", 1),
                self.assertRaises(LifecycleError) as raised,
            ):
                capture_task_change_set(root, baseline=baseline, write_paths=["src"])
            self.assertEqual(raised.exception.code, "task-snapshot-file-limit")


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "tests@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "ALK Tests"], cwd=root, check=True)
    source = root / "src/task.py"
    source.parent.mkdir(parents=True)
    source.write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/task.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=root, check=True)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


if __name__ == "__main__":
    unittest.main()
