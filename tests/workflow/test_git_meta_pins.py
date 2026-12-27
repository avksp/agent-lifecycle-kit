"""Git metadata pins across the public task-start and task-result transitions."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.changesets.git_io import run_bounded_command
from agent_lifecycle.changesets.git_meta import MAX_GIT_DIRECTORY_REFERENCE_BYTES, hold_linked_git_source
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, write_json_create
from agent_lifecycle.contracts.authority_io import open_authority_read
from agent_lifecycle.contracts.operator_signature_schemas import operator_authority_marker
from agent_lifecycle.workflow import commit_task_result, rework_task, start_task
from agent_lifecycle.workflow.task_snapshots import capture_linked_task_product
from tests.cli.helpers import _run_cli
from tests.contracts.test_operator_signature import policy
from tests.workflow.helpers import _fresh_result, _result, _review, _write_state

RESULT_PATH = "work/WS-01/attempt-1/task-result.json"
REVIEW_PATH = "work/WS-01/attempt-1/task-review.json"


class GitMetaPinCommitTests(unittest.TestCase):
    def test_linked_snapshot_counts_ignored_files_before_scoping_to_task_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            controller, source, baseline = _linked_checkout(Path(tmp).resolve())
            (source / ".gitignore").write_bytes(b"*.out\n")
            (source / "src/product.out").write_bytes(b"worker")
            (controller / "src/product.out").write_bytes(b"controller")
            with hold_linked_git_source(controller, source, baseline) as identity:
                with (
                    patch("agent_lifecycle.changesets.snapshot.MAX_CHANGED_FILES", 1),
                    self.assertRaises(LifecycleError) as refusal,
                ):
                    capture_linked_task_product(identity, ["src"])
                self.assertEqual(refusal.exception.code, "task-snapshot-file-limit")
                snapshot = capture_linked_task_product(identity, ["src"])
            self.assertEqual(snapshot["allChangedFiles"], [".gitignore", "src/product.out"])
            self.assertEqual(snapshot["changedFiles"], ["src/product.out"])
            self.assertEqual(snapshot["entries"][0]["sha256"], hashlib.sha256(b"worker").hexdigest())

    def test_linked_source_holds_distinct_checkout_at_the_shared_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            controller, source, baseline = _linked_checkout(Path(tmp).resolve())
            with hold_linked_git_source(controller, source, baseline) as identity:
                self.assertEqual(identity.root, source)
                self.assertEqual((identity.baseline, identity.head), (baseline, baseline))
                self.assertEqual(identity.common_directory, controller / ".git")
                self.assertNotEqual(identity.git_directory, identity.common_directory)
                self.assertNotEqual(identity.root_identity, identity.git_directory_identity)

            (source / "src/example.py").write_bytes(b"value = 20\n")
            _git(source, "commit", "-qam", "worker change")
            with hold_linked_git_source(controller, source, baseline) as identity:
                self.assertEqual(identity.baseline, baseline)
                self.assertEqual(identity.head, _git(source, "rev-parse", "HEAD"))
                self.assertNotEqual(identity.head, baseline)

    def test_linked_source_refuses_an_unrelated_checkout_or_the_controller_itself(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            controller, _, baseline = _linked_checkout(parent)
            foreign = parent / "foreign"
            foreign.mkdir()
            _init_git(foreign)
            for repository in (controller, foreign):
                with self.subTest(repository=repository.name):
                    with (
                        self.assertRaises(LifecycleError) as caught,
                        hold_linked_git_source(controller, repository, baseline),
                    ):
                        self.fail("source must be refused before capture")
                    self.assertEqual(caught.exception.code, "git-source-worktree-unavailable")

    def test_linked_source_propagates_the_callers_validation_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            controller, source, baseline = _linked_checkout(Path(tmp).resolve())
            errors = (
                LifecycleError("fixture-validation-invalid", "fixture evidence failed validation"),
                FileNotFoundError("fixture input is missing"),
                OSError("fixture reading failed"),
            )
            for error in errors:
                with self.subTest(error=type(error).__name__):
                    with self.assertRaises(type(error)) as caught, hold_linked_git_source(controller, source, baseline):
                        raise error
                    self.assertIs(caught.exception, error)

    def test_native_linked_start_and_result_refuse_a_copy_and_accept_the_registered_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            main, root, revision = _linked_checkout(parent)
            state_path = _ready_state(root, revision, nested=True)
            copied_start = parent / "copied-start"
            shutil.copytree(root, copied_start)
            copied_state = copied_start / state_path.relative_to(root)
            self._assert_native_refused(copied_state, copied_start, revision, "start")

            if os.name == "posix":
                # Simulate changed pathname observations while directory descriptors stay stable.
                lstat = Path.lstat

                def rebind_pathname(path: Path) -> os.stat_result:
                    if path in {copied_start, copied_start / ".git"}:
                        path = root / path.relative_to(copied_start)
                    return lstat(path)

                with patch.object(Path, "lstat", rebind_pathname):
                    self._assert_native_refused(copied_state, copied_start, revision, "start")

            self._assert_native_pins(state_path, root, revision, main / ".git")
            _write_fresh_result(root, state_path)
            copied_result = parent / "copied-result"
            shutil.copytree(root, copied_result)
            self._assert_native_refused(copied_result / state_path.relative_to(root), copied_result, revision, "result")

            code, status = _native_transition(state_path, root, revision, "result")
            self.assertEqual(code, 0, status)
            self.assertEqual(status["tasks"][0]["status"], "VERIFYING")

    def test_native_start_accepts_git_generated_relative_worktree_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            main, root = parent / "main", parent / "relative checkout"
            main.mkdir()
            revision = _init_git(main)
            try:
                _git(main, "worktree", "add", "--relative-paths", "--detach", "-q", str(root), revision)
            except subprocess.CalledProcessError as exc:
                if "unknown option" in exc.stderr and "relative-paths" in exc.stderr:
                    self.skipTest("this Git version does not support worktree add --relative-paths")
                raise
            git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
            self.assertFalse(Path(os.fsdecode((git_dir / "gitdir").read_bytes().strip())).is_absolute())
            self._assert_native_pins(_ready_state(root, revision, nested=True), root, revision, main / ".git")

    def test_native_start_accepts_moved_worktrees_separate_git_dirs_and_clones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            main, old, revision = _linked_checkout(parent)
            moved, root, admin, clone = (parent / name for name in ("moved", "separate", "admin", "clone"))
            _git(main, "worktree", "move", str(old), str(moved))
            root.mkdir()
            separate_revision = _init_git(root, "--separate-git-dir", str(admin))
            _git(parent, "clone", "-q", str(root), str(clone))
            for checkout, common, sha in (
                (moved, main / ".git", revision), (root, admin, separate_revision), (clone, clone / ".git", separate_revision),
            ):
                with self.subTest(checkout=checkout.name):
                    state_path = _ready_state(checkout, sha, nested=True)
                    self._assert_native_pins(state_path, checkout, sha, common)

    def test_native_start_accepts_a_case_alias_for_the_same_checkout_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main, root, revision = _linked_checkout(Path(tmp).resolve())
            alias = root.with_name("LINKED")
            if not alias.is_dir():
                self.skipTest("the temporary filesystem uses case-sensitive paths")
            git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
            marker = alias / (".GIT" if os.name == "nt" else ".git")
            (git_dir / "gitdir").write_bytes(os.fsencode(marker.as_posix()) + b"\n")
            self._assert_native_pins(_ready_state(root, revision, nested=True), root, revision, main / ".git")

    def test_start_rejects_bad_linked_registration_before_pin_or_git_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main, root, revision = _linked_checkout(Path(tmp).resolve())
            git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
            reference = git_dir / "gitdir"
            state_path = _ready_state(root, revision, nested=True)
            parked = main / ".git" / git_dir.name
            shutil.copytree(git_dir, parked)
            (parked / "commondir").write_bytes(b"..\n")
            reference.unlink()
            malformed = (
                None,
                b"\0\n",
                os.fsencode(root / ".git") + b"/\n",
                b"x" * (MAX_GIT_DIRECTORY_REFERENCE_BYTES + 1),
            )
            for data in malformed:
                with self.subTest(size=len(data) if data is not None else None):
                    if data is not None:
                        reference.write_bytes(data)
                    with (
                        patch("agent_lifecycle.changesets.git_meta.run_bounded_command") as probe,
                        patch("agent_lifecycle.changesets.git_meta.open_authority_read", wraps=open_authority_read) as read,
                    ):
                        self._assert_native_refused(state_path, root, revision, "start")
                    probe.assert_not_called()
                    self.assertEqual([call.args[0].name for call in read.call_args_list], [".git", "commondir", "gitdir"])

            marker = root / ".git"
            # Git for Windows hides the marker, which prevents opening it for truncation.
            marker.unlink()
            marker.write_bytes(b"gitdir: " + os.fsencode(parked.as_posix()) + b"\n")
            with patch("agent_lifecycle.changesets.git_meta.run_bounded_command") as probe:
                self._assert_native_refused(state_path, root, revision, "start")
            probe.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Windows authority handles deny replacement of the held registration")
    def test_start_rejects_replaced_registration_after_git_observation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, root, revision = _linked_checkout(Path(tmp).resolve())
            reference = Path(_git(root, "rev-parse", "--absolute-git-dir")) / "gitdir"
            replacement = reference.with_name("replacement")
            replacement.write_bytes(reference.read_bytes())
            state_path = _ready_state(root, revision, nested=True)

            def replace_after_probe(*args, **kwargs):
                observed = run_bounded_command(*args, **kwargs)
                replacement.replace(reference)
                return observed

            with patch("agent_lifecycle.changesets.git_meta.run_bounded_command", side_effect=replace_after_probe):
                self._assert_native_refused(state_path, root, revision, "start")

    def _assert_native_pins(self, state_path: Path, root: Path, revision: str, common: Path) -> None:
        code, status = _native_transition(state_path, root, revision, "start")
        self.assertEqual(code, 0, status)
        self.assertEqual(status["tasks"][0]["status"], "RUNNING")
        self.assertEqual(_read_state(state_path)["tasks"][0]["gitMetaPins"], {
            ".git/info/exclude": _digest(common / "info/exclude"),
            ".gitattributes": None,
            ".git/config": _digest(common / "config"),
        })

    def _assert_native_refused(self, state_path: Path, root: Path, revision: str, transition: str) -> None:
        before = _snapshot(root)
        code, status = _native_transition(state_path, root, revision, transition)
        self.assertEqual(code, 2, status)
        self.assertEqual(status["code"], "git-meta-pins-unavailable")
        self.assertEqual(_snapshot(root), before)

    def test_start_persists_pins_and_result_accepts_unchanged_metadata(self) -> None:
        for schema in ("agent-workflow-state.v7", "agent-workflow-state.v3"):
            with self.subTest(schema=schema), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                revision = _init_git(root)
                state_path = _ready_state(root, revision, schema=schema)

                status = _start(state_path, revision)

                state = _read_state(state_path)
                self.assertEqual(state["schemaVersion"], schema)
                self.assertEqual(state["stateRevision"], 2)
                self.assertEqual(status["tasks"][0]["status"], "RUNNING")
                self.assertEqual(state["tasks"][0]["attempt"], 1)
                self.assertEqual(state["tasks"][0]["attemptBaseRevision"], revision)
                self.assertEqual(state["tasks"][0]["gitMetaPins"], {
                    ".git/info/exclude": _digest(root / ".git/info/exclude"),
                    ".gitattributes": None,
                    ".git/config": _digest(root / ".git/config"),
                })

                _write_fresh_result(root, state_path)
                status = _commit_result(state_path, revision)

                self.assertEqual(status["tasks"][0]["status"], "VERIFYING")
                state = _read_state(state_path)
                self.assertEqual(state["stateRevision"], 3)
                self.assertEqual(state["tasks"][0]["result"]["path"], RESULT_PATH)

    def test_linked_worktree_pins_and_checks_common_metadata(self) -> None:
        for relative in (".git/info/exclude", ".gitattributes", ".git/config"):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as tmp:
                main = Path(tmp) / "main"
                main.mkdir()
                revision = _init_git(main)
                root = Path(tmp).resolve() / "linked"
                _git(main, "worktree", "add", "--detach", "-q", str(root), revision)
                self.assertTrue((root / ".git").is_file())
                self.assertEqual(_git(root, "rev-parse", "HEAD"), revision)
                common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                self.assertEqual(common, (main / ".git").resolve())
                (root / ".gitattributes").write_bytes(b"* text=auto\n")
                state_path = _ready_state(root, revision, nested=True)
                with chdir(root):
                    _start(state_path, revision)
                self.assertEqual(_read_state(state_path)["tasks"][0]["gitMetaPins"], {
                    ".git/info/exclude": _digest(common / "info/exclude"),
                    ".gitattributes": _digest(root / ".gitattributes"),
                    ".git/config": _digest(common / "config"),
                })
                _write_fresh_result(root, state_path)
                target = main / relative if relative.startswith(".git/") else root / relative
                original = target.read_bytes()
                target.write_bytes(original + b"# changed after start\n")
                before = _snapshot(root)

                with chdir(root), self.assertRaises(LifecycleError) as caught:
                    _commit_result(state_path, revision)

                self.assertEqual(caught.exception.code, "git-meta-pins-changed")
                self.assertEqual(caught.exception.details["changed"], [relative])
                self.assertEqual(
                    caught.exception.details["nextAction"], "restore the original git metadata or re-run start"
                )
                self.assertEqual(_snapshot(root), before)
                task = _read_state(state_path)["tasks"][0]
                self.assertEqual(task["status"], "RUNNING")
                self.assertNotIn("result", task)

                target.write_bytes(original)
                with chdir(root):
                    self.assertEqual(_commit_result(state_path, revision)["tasks"][0]["status"], "VERIFYING")

    def test_result_accepts_attempt_started_before_pinning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            revision = _init_git(root)
            state_path = _ready_state(root, revision, schema="agent-workflow-state.v3")
            state = _read_state(state_path)
            state["stateRevision"] = 2
            task = state["tasks"][0]
            task.update({"status": "RUNNING", "attempt": 1, "attemptBaseRevision": revision})
            state_path.write_bytes(canonical_bytes(state) + b"\n")
            self.assertNotIn("gitMetaPins", task)
            result = _result(attempt=1)
            result["sourceRevision"] = revision
            result["changeSet"]["baselineSha"] = revision
            write_json_create(root / RESULT_PATH, result)

            self.assertEqual(_commit_result(state_path, revision)["tasks"][0]["status"], "VERIFYING")
            self.assertNotIn("gitMetaPins", _read_state(state_path)["tasks"][0])

    def test_result_rejects_malformed_present_pins_without_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            revision = _init_git(root)
            state_path = _ready_state(root, revision)
            _start(state_path, revision)
            _write_fresh_result(root, state_path)
            state = _read_state(state_path)
            task = state["tasks"][0]
            valid = task["gitMetaPins"]
            missing = {key: value for key, value in valid.items() if key != ".gitattributes"}
            malformed = {
                "null record": None,
                "list record": [],
                "empty record": {},
                "missing null pin": missing,
                "extra pin": {**valid, "other": None},
                "numeric digest": {**valid, ".gitattributes": 1},
                "short digest": {**valid, ".gitattributes": "a" * 63},
                "uppercase digest": {**valid, ".gitattributes": "A" * 64},
                "non-hex digest": {**valid, ".gitattributes": "g" * 64},
                "trailing newline": {**valid, ".gitattributes": "a" * 64 + "\n"},
            }
            for label, pins in malformed.items():
                with self.subTest(label=label):
                    task["gitMetaPins"] = pins
                    state_path.write_bytes(canonical_bytes(state) + b"\n")
                    self._assert_result_refused(root, state_path, revision, "git-meta-pins-invalid")

            task["gitMetaPins"] = valid
            state_path.write_bytes(canonical_bytes(state) + b"\n")
            self.assertEqual(_commit_result(state_path, revision)["tasks"][0]["status"], "VERIFYING")

    def test_result_refuses_common_directory_disagreement_without_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            revision = _init_git(root)
            state_path = _ready_state(root, revision)
            _start(state_path, revision)
            _write_fresh_result(root, state_path)
            git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
            reported = subprocess.CompletedProcess(
                [], 0, b"\n".join((os.fsencode(git_dir), os.fsencode(root.resolve()), b"")),
            )

            with (
                patch("agent_lifecycle.changesets.git_meta.run_bounded_command", return_value=reported) as probe,
                patch("agent_lifecycle.changesets.git_meta.open_authority_read", wraps=open_authority_read) as read,
            ):
                self._assert_result_refused(root, state_path, revision, "git-meta-pins-unavailable")

            probe.assert_called_once()
            self.assertIs(probe.call_args.kwargs["isolate_git_environment"], True)
            self.assertEqual([call.args[0].name for call in read.call_args_list], ["commondir"])
            self.assertEqual(_commit_result(state_path, revision)["tasks"][0]["status"], "VERIFYING")

    def test_result_refuses_non_regular_pin_without_publishing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            revision = _init_git(root)
            state_path = _ready_state(root, revision)
            _start(state_path, revision)
            _write_fresh_result(root, state_path)
            (root / ".gitattributes").mkdir()

            self._assert_result_refused(root, state_path, revision, "git-meta-pins-unavailable")

    def test_non_git_start_leaves_pins_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = _ready_state(root)

            self.assertEqual(_start(state_path, "source")["tasks"][0]["status"], "RUNNING")
            self.assertNotIn("gitMetaPins", _read_state(state_path)["tasks"][0])

    def test_rework_start_requires_git_and_records_fresh_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repository"
            root.mkdir()
            revision = _init_git(root)
            state_path = _ready_state(root, revision)
            state = _read_state(state_path)
            state["budgets"].update({"maxTaskAttempts": 2, "remediationMode": "ask"})
            state_path.write_bytes(canonical_bytes(state) + b"\n")
            _start(state_path, revision)
            _write_fresh_result(root, state_path)
            _commit_result(state_path, revision)
            task = _read_state(state_path)["tasks"][0]
            first_pins = task["gitMetaPins"]
            review = _review(attempt=1, result_hash=task["result"]["sha256"])
            finding = "F-PINS"
            review.update({
                "verdict": "REWORK",
                "findings": [{"id": finding, "severity": "HIGH", "status": "open", "message": "Revise fixture work"}],
            })
            write_json_create(root / REVIEW_PATH, review)
            rework_task(
                state_path,
                task_id="WS-01",
                operation_id="rework",
                expected_revision=3,
                source_revision=revision,
                review_path=REVIEW_PATH,
                finding_ids=[finding],
                reason="unit rework",
            )
            retry = {"operation_id": "restart", "expected_revision": 4}
            parked = Path(tmp) / "git-directory"
            (root / ".git").rename(parked)
            before = _snapshot(root)

            with self.assertRaises(LifecycleError) as caught:
                _start(state_path, revision, **retry)
            self.assertEqual(caught.exception.code, "git-meta-pins-unavailable")
            self.assertEqual(_snapshot(root), before)

            parked.rename(root / ".git")
            exclude = root / ".git/info/exclude"
            exclude.write_bytes(b"# next attempt exclude\n")
            _start(state_path, revision, **retry)
            task = _read_state(state_path)["tasks"][0]
            self.assertEqual((task["status"], task["attempt"]), ("RUNNING", 2))
            self.assertEqual(task["gitMetaPins"], {**first_pins, ".git/info/exclude": _digest(exclude)})

    def test_start_rejects_malformed_git_marker_and_missing_gitdir(self) -> None:
        for marker in (b"invalid\n", b"gitdir: missing\n"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = _ready_state(root)
                (root / ".git").write_bytes(marker)

                self._assert_start_refused(root, state_path, "source")

    def test_start_rejects_invalid_git_directory_inside_another_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp)
            revision = _init_git(main)
            root = main / "other"
            (root / ".git").mkdir(parents=True)
            state_path = _ready_state(root, revision)

            self._assert_start_refused(root, state_path, revision)

    def test_start_rejects_invalid_common_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "main"
            main.mkdir()
            revision = _init_git(main)
            root = Path(tmp) / "linked"
            _git(main, "worktree", "add", "--detach", "-q", str(root), revision)
            git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
            (git_dir / "commondir").write_bytes(b"../missing\n")
            state_path = _ready_state(root, revision)

            self._assert_start_refused(root, state_path, revision)

    def test_start_rejects_disagreement_about_common_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "main"
            main.mkdir()
            revision = _init_git(main)
            root = Path(tmp) / "other"
            root.mkdir()
            _git(root, "init", "-q")
            common = (main / ".git").resolve()
            (root / ".git/commondir").write_text(common.as_posix() + "\n", encoding="utf-8")
            self.assertEqual(Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")), common)
            state_path = _ready_state(root, revision)

            self._assert_start_refused(root, state_path, revision)

    def test_start_rejects_unreadable_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            revision = _init_git(root)
            state_path = _ready_state(root, revision)
            exclude = root / ".git/info/exclude"
            exclude.unlink()
            exclude.mkdir()

            self._assert_start_refused(root, state_path, revision)

    def _assert_start_refused(self, root: Path, state_path: Path, revision: str) -> None:
        before = _snapshot(root)
        with self.assertRaises(LifecycleError) as caught:
            _start(state_path, revision)
        self.assertEqual(caught.exception.code, "git-meta-pins-unavailable")
        self.assertEqual(_snapshot(root), before)

    def _assert_result_refused(self, root: Path, state_path: Path, revision: str, code: str) -> None:
        before = _snapshot(root)
        with self.assertRaises(LifecycleError) as caught:
            _commit_result(state_path, revision)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(_snapshot(root), before)
        self.assertEqual(_git(root, "rev-parse", "HEAD"), revision)


def _ready_state(
    root: Path, revision: str = "source", *, schema: str = "agent-workflow-state.v7", nested: bool = False,
) -> Path:
    state_dir = root / "work" if nested else root
    state_dir.mkdir(exist_ok=True)
    state_path = _write_state(state_dir, phase="RUNNING")
    state = _read_state(state_path)
    state["sourceRevision"] = revision
    if schema == "agent-workflow-state.v7":
        signature_policy = policy()
        state.update({
            "schemaVersion": schema,
            "startMode": "approval-required",
            "packageRoot": ".." if nested else ".",
            "operationLedger": {},
            "priorSnapshots": [],
            "storage": {
                "schemaVersion": "agent-workflow-storage.v1",
                "root": state_path.relative_to(root).as_posix() + ".storage",
            },
            "operatorSignaturePolicy": signature_policy,
            "operatorSignatureAuthority": operator_authority_marker(signature_policy),
        })
    state_path.write_bytes(canonical_bytes(state) + b"\n")
    return state_path


def _start(state_path: Path, revision: str, *, operation_id: str = "start", expected_revision: int = 1) -> dict:
    return start_task(
        state_path,
        task_id="WS-01",
        operation_id=operation_id,
        expected_revision=expected_revision,
        source_revision=revision,
        reason="unit consumer",
    )


def _commit_result(state_path: Path, revision: str) -> dict:
    return commit_task_result(
        state_path,
        task_id="WS-01",
        operation_id="result",
        expected_revision=2,
        source_revision=revision,
        result_path=RESULT_PATH,
        reason="unit consumer result",
    )


def _init_git(root: Path, *init_options: str) -> str:
    _git(root, "init", "-q", *init_options)
    _git(root, "config", "user.email", "sec04@example.invalid")
    _git(root, "config", "user.name", "SEC-04 fixture")
    info = Path(_git(root, "rev-parse", "--absolute-git-dir")) / "info"
    info.mkdir(exist_ok=True)
    (info / "exclude").write_bytes(b"# fixture exclude\n")
    (root / "src").mkdir()
    (root / "src/example.py").write_bytes(b"value = 1\n")
    _git(root, "add", "src/example.py")
    _git(root, "commit", "-qm", "fixture baseline")
    return _git(root, "rev-parse", "HEAD")


def _linked_checkout(parent: Path) -> tuple[Path, Path, str]:
    main, linked = parent / "main", parent / "linked"
    main.mkdir()
    revision = _init_git(main)
    _git(main, "worktree", "add", "--detach", "-q", str(linked), revision)
    return main, linked, revision


def _git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ["git", *args], cwd=root, env=env, check=True, capture_output=True, text=True, timeout=10,
    ).stdout.strip()


def _native_transition(state_path: Path, root: Path, revision: str, transition: str) -> tuple[int, dict]:
    result_args = ["--result", RESULT_PATH] if transition == "result" else []
    with chdir(root):
        return _run_cli([
            "workflow", f"task-{transition}", "--state", str(state_path), "--task", "WS-01",
            "--operation-id", f"native-{transition}", "--expected-revision", "2" if result_args else "1",
            "--source-revision", revision, "--reason", "checkout registration test", *result_args,
        ])


def _write_fresh_result(root: Path, state_path: Path) -> None:
    (root / "src/example.py").write_bytes(b"value = 2\n")
    write_json_create(root / RESULT_PATH, _fresh_result(root, state_path, attempt=1))


def _read_state(path: Path) -> dict:
    return json.loads(path.read_bytes())


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if ".git" not in path.relative_to(root).parts and path.is_file()
    }


if __name__ == "__main__":
    unittest.main()
