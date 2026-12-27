from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_lifecycle.changesets import changed_files, git  # noqa: E402
from agent_lifecycle.contracts import LifecycleError  # noqa: E402


class GitRevisionOwnershipTests(unittest.TestCase):
    def test_revision_requests_isolation_from_bounded_transport(self) -> None:
        root = Path("root")
        object_id = "a" * 40
        response = subprocess.CompletedProcess([], 0, stdout=(object_id + "\n").encode("ascii"))
        with patch.object(git, "run_bounded_command", return_value=response) as bounded:
            self.assertEqual(git.resolve_revision(root, "HEAD"), object_id)
        bounded.assert_called_once_with(
            ["git", "rev-parse", "--verify", "--end-of-options", "HEAD^{commit}"],
            cwd=root,
            timeout_seconds=git.GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=128,
            isolate_git_environment=True,
        )

    def test_revision_does_not_retry_native_ownership_refusal(self) -> None:
        refusal = LifecycleError(
            "bounded-process-group-unavailable",
            "Cannot own the Windows child group",
        )
        with (
            patch.object(git, "run_bounded_command", side_effect=refusal) as bounded,
            self.assertRaises(LifecycleError) as caught,
        ):
            git.resolve_revision(Path("root"), "HEAD")
        self.assertEqual(caught.exception.code, "invalid-git-revision")
        self.assertIs(caught.exception.__cause__, refusal)
        bounded.assert_called_once_with(
            ["git", "rev-parse", "--verify", "--end-of-options", "HEAD^{commit}"],
            cwd=Path("root"),
            timeout_seconds=git.GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=128,
            isolate_git_environment=True,
        )

    def test_revision_failures_preserve_cause_without_retry(self) -> None:
        cases = (
            LifecycleError("bounded-process-group-unavailable", "Windows group API is unavailable"),
            LifecycleError("bounded-process-timeout", "timeout"),
            LifecycleError("bounded-process-output-limit", "overflow"),
            LifecycleError("bounded-process-cleanup-failed", "cleanup"),
            OSError("unavailable"),
        )
        for failure in cases:
            with self.subTest(failure=str(failure)), patch.object(git, "run_bounded_command", side_effect=failure) as bounded:
                with self.assertRaises(LifecycleError) as caught:
                    git.resolve_revision(Path("root"), "HEAD")
                self.assertEqual(caught.exception.code, "invalid-git-revision")
                self.assertIs(caught.exception.__cause__, failure)
                self.assertEqual(bounded.call_count, 1)


class GitChangedFilesTests(unittest.TestCase):
    def test_changed_paths_request_isolation_from_bounded_transport(self) -> None:
        root = Path("root")
        paths = ["unstaged.txt", "staged.txt", "untracked with space.txt"]
        responses = [subprocess.CompletedProcess([], 0, stdout=(path + "\0").encode("utf-8")) for path in paths]
        for discover, expected, prefix, ignore_flags in (
            (changed_files, sorted(paths), ["git"], ["--exclude-standard"]),
            (
                git.changed_path_inventory,
                git.GitPathInventory(("staged.txt", "unstaged.txt"), (paths[2],)),
                ["git", "--git-dir=.git", "--work-tree=."],
                [],
            ),
        ):
            with self.subTest(discover=discover.__name__), patch.object(
                git, "run_bounded_command", side_effect=responses
            ) as bounded:
                self.assertEqual(discover(root), expected)
            diff = [*prefix, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z"]
            self.assertEqual(
                [call.args[0] for call in bounded.call_args_list],
                [[*diff, "--"], [*diff, "--cached", "--"], [*prefix, "ls-files", "--others", *ignore_flags, "-z"]],
            )
            for invocation in bounded.call_args_list:
                self.assertEqual(
                    invocation.kwargs,
                    {
                        "cwd": root,
                        "timeout_seconds": git.GIT_TIMEOUT_SECONDS,
                        "max_stdout_bytes": git.MAX_GIT_OUTPUT_BYTES,
                        "isolate_git_environment": True,
                    },
                )

    def test_inventory_pins_the_worktree_during_baseline_resolution_and_discovery(self) -> None:
        root = Path("root")
        object_id = "a" * 40
        responses = [
            subprocess.CompletedProcess([], 0, stdout=f"{object_id}\n".encode("ascii")),
            subprocess.CompletedProcess([], 0, stdout=b"guide.md\0"),
            subprocess.CompletedProcess([], 0, stdout=b"draft.md\0"),
        ]
        with patch.object(git, "run_bounded_command", side_effect=responses) as bounded:
            self.assertEqual(
                git.changed_path_inventory(root, base="HEAD"), git.GitPathInventory(("guide.md",), ("draft.md",))
            )
        prefix = ["git", "--git-dir=.git", "--work-tree=."]
        diff = [*prefix, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z"]
        self.assertEqual(
            [call.args[0] for call in bounded.call_args_list],
            [
                [*prefix, "rev-parse", "--verify", "--end-of-options", "HEAD^{commit}"],
                [*diff, "--end-of-options", object_id, "--"],
                [*prefix, "ls-files", "--others", "-z"],
            ],
        )
        limits = (128, git.MAX_GIT_OUTPUT_BYTES, git.MAX_GIT_OUTPUT_BYTES)
        for invocation, byte_limit in zip(bounded.call_args_list, limits, strict=True):
            self.assertEqual(
                invocation.kwargs,
                {
                    "cwd": root,
                    "timeout_seconds": git.GIT_TIMEOUT_SECONDS,
                    "max_stdout_bytes": byte_limit,
                    "isolate_git_environment": True,
                },
            )

    def test_inventory_uses_the_selected_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "main"
            linked = Path(tmp) / "linked"
            main.mkdir()
            _git(main, "init")
            _git(main, "config", "user.email", "test@example.com")
            _git(main, "config", "user.name", "Test User")
            (main / "guide.md").write_text("baseline\n", encoding="utf-8")
            _git(main, "add", "guide.md")
            _git(main, "commit", "-m", "baseline")
            _git(main, "worktree", "add", "--detach", str(linked), "HEAD")
            (main / "main draft.md").write_text("draft\n", encoding="utf-8")
            (linked / "guide.md").write_text("linked update\n", encoding="utf-8")
            (linked / "linked draft.md").write_text("draft\n", encoding="utf-8")
            self.assertEqual(
                git.changed_path_inventory(linked, base="HEAD"),
                git.GitPathInventory(("guide.md",), ("linked draft.md",)),
            )

    def test_inventory_includes_ignored_product_paths_in_every_directory(self) -> None:
        roots = ("dev", "out", "plans", "release", "tasks", "work")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _git(root, "init")
            _git(root, "config", "user.email", "test@example.com")
            _git(root, "config", "user.name", "Test User")
            (root / ".gitignore").write_text("drafts/\n", encoding="utf-8")
            (root / ".git/info/exclude").write_text("local notes.md\n", encoding="utf-8")
            excludes_file = Path(tmp) / "personal-ignore"
            excludes_file.write_text("personal outline.md\n", encoding="utf-8")
            _git(root, "config", "core.excludesFile", str(excludes_file))
            for directory in roots:
                (root / directory / "drafts").mkdir(parents=True)
                for name in ("current.md", "old.md"):
                    (root / directory / name).write_text("baseline\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-m", "baseline")

            ignored_names = ("drafts/draft guide.md", "local notes.md", "personal outline.md")
            for directory in roots:
                (root / directory / "current.md").write_text("updated\n", encoding="utf-8")
                (root / directory / "old.md").unlink()
                for name in ("new.md", "next guide.md", *ignored_names):
                    (root / directory / name).write_text("new content\n", encoding="utf-8")
                _git(root, "add", f"{directory}/new.md")

            tracked = sorted(f"{directory}/{name}" for directory in roots for name in ("current.md", "new.md", "old.md"))
            visible_untracked = [f"{directory}/next guide.md" for directory in roots]
            ignored = [f"{directory}/{name}" for directory in roots for name in ignored_names]
            inventory = git.GitPathInventory(tuple(tracked), tuple(sorted(visible_untracked + ignored)))
            for base in (None, "HEAD"):
                with self.subTest(base=base):
                    self.assertEqual(git.changed_path_inventory(root, base=base), inventory)
                    self.assertEqual(changed_files(root, base=base), sorted(tracked + visible_untracked))

            _git(root, "add", "-u")
            _git(root, "commit", "-m", "update guides")
            self.assertEqual(git.changed_path_inventory(root).tracked, ())
            self.assertEqual(git.changed_path_inventory(root, base="HEAD~1"), inventory)
            self.assertEqual(changed_files(root, base="HEAD~1"), sorted(tracked + visible_untracked))

    def test_tracked_deletion_takes_precedence_over_untracked_recreation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init")
            _git(root, "config", "user.email", "test@example.com")
            _git(root, "config", "user.name", "Test User")
            path = root / "guide.md"
            path.write_text("baseline\n", encoding="utf-8")
            _git(root, "add", path.name)
            _git(root, "commit", "-m", "baseline")
            _git(root, "rm", path.name)
            path.write_text("new guide\n", encoding="utf-8")
            for base in (None, "HEAD"):
                with self.subTest(base=base):
                    self.assertEqual(git.changed_path_inventory(root, base=base), git.GitPathInventory((path.name,), ()))
                    self.assertEqual(changed_files(root, base=base), [path.name])

    def test_inventory_fails_closed_when_git_returns_non_utf8(self) -> None:
        empty = subprocess.CompletedProcess([], 0, stdout=b"")
        undecodable = subprocess.CompletedProcess([], 0, stdout=b"guide.md\0notes\xff.md\0")
        for responses in ([undecodable], [empty, empty, undecodable]):
            with patch.object(git, "run_bounded_command", side_effect=responses):
                with self.assertRaises(LifecycleError) as raised:
                    git.changed_path_inventory(Path("root"))
                self.assertEqual(raised.exception.code, "git-path-encoding")

    def test_renames_preserve_both_paths_for_every_diff_mode_and_config(self) -> None:
        for renames in ("true", "false", "copies"):
            for mode in ("staged", "unstaged", "baseline"):
                with self.subTest(renames=renames, mode=mode), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _git(root, "init")
                    _git(root, "config", "user.email", "test@example.com")
                    _git(root, "config", "user.name", "Test User")
                    _git(root, "config", "diff.renames", renames)
                    (root / "protected.txt").write_text("unchanged content\n", encoding="utf-8")
                    _git(root, "add", ".")
                    _git(root, "commit", "-m", "baseline")
                    (root / "protected.txt").rename(root / "allowed.txt")
                    if mode != "unstaged":
                        _git(root, "add", "-A")
                    base = "HEAD" if mode == "baseline" else None
                    self.assertEqual(changed_files(root, base=base), ["allowed.txt", "protected.txt"])
                    inventory = (
                        git.GitPathInventory(("protected.txt",), ("allowed.txt",))
                        if mode == "unstaged"
                        else git.GitPathInventory(("allowed.txt", "protected.txt"), ())
                    )
                    self.assertEqual(git.changed_path_inventory(root, base=base), inventory)

    def test_copy_does_not_claim_unchanged_source_as_write(self) -> None:
        for renames in ("true", "false", "copies"):
            for mode in ("staged", "unstaged", "baseline"):
                with self.subTest(renames=renames, mode=mode), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _git(root, "init")
                    _git(root, "config", "user.email", "test@example.com")
                    _git(root, "config", "user.name", "Test User")
                    _git(root, "config", "diff.renames", renames)
                    (root / "protected.txt").write_text("same content\n", encoding="utf-8")
                    _git(root, "add", ".")
                    _git(root, "commit", "-m", "baseline")
                    source = (root / "protected.txt").read_bytes()
                    (root / "copy.txt").write_bytes(source)
                    if mode != "unstaged":
                        _git(root, "add", ".")
                    self.assertEqual(changed_files(root, base="HEAD" if mode == "baseline" else None), ["copy.txt"])
                    self.assertEqual((root / "protected.txt").read_bytes(), source)

    def test_changed_files_reports_staged_unstaged_and_untracked_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init")
            (root / "staged.txt").write_text("staged\n", encoding="utf-8")
            _git(root, "add", "staged.txt")
            (root / "staged.txt").write_text("staged updated\n", encoding="utf-8")
            (root / "untracked.txt").write_text("untracked\n", encoding="utf-8")
            self.assertEqual(changed_files(root), ["staged.txt", "untracked.txt"])

    def test_option_shaped_revision_is_rejected_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init")
            _git(root, "config", "user.email", "test@example.com")
            _git(root, "config", "user.name", "Test User")
            (root / "tracked.txt").write_text("tracked\n", encoding="utf-8")
            _git(root, "add", "tracked.txt")
            _git(root, "commit", "-m", "initial")
            sentinel = root / "read-only-must-not-write"

            with self.assertRaises(LifecycleError) as raised:
                changed_files(root, base=f"--output={sentinel}")

            self.assertEqual(raised.exception.code, "invalid-git-revision")
            self.assertFalse(sentinel.exists())

    def test_missing_revision_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init")
            for discover in (changed_files, git.changed_path_inventory):
                with self.subTest(discover=discover.__name__), self.assertRaises(LifecycleError) as raised:
                    discover(root, base="does-not-exist")
                self.assertEqual(raised.exception.code, "invalid-git-revision")


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )


if __name__ == "__main__":
    unittest.main()
