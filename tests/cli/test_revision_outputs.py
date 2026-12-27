"""Read-only revision output checks before handing a plan to a reviewer."""

import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts import LifecycleError, canonical_digest, sha256_hex, write_json_create
from agent_lifecycle.contracts.workflow_storage_context import StorageOperation
from agent_lifecycle.workflow import adoption_paths
from agent_lifecycle.workflow.artifacts import artifact_identity
from tests.cli.helpers import _run_cli
from tests.cli.test_plan_check_output import _FIXTURE
from tests.workflow.helpers import _write_canonical_fixture, _write_state


class RevisionOutputsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.path = _write_state(self.root, phase="RUNNING")
        self.manifest = json.loads(_FIXTURE.read_bytes())
        self.manifest["planRevision"] = 2
        self.manifest["package"].update(id="package", artifactRoot="out")
        self.manifest["acceptance"]["evidence"] = [
            {"id": "EV-01", "required": True, "artifactPath": "ev/{attempt}.json"},
            {"id": "EV-02"},
        ]
        self.base = ["plan", "check", "--manifest", "plan.json"]

    def check(self, *, previous="run.state.json", expected=0):
        Path("plan.json").write_text(json.dumps(self.manifest), encoding="utf-8")

        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file() and not p.is_symlink()}

        before = snapshot()
        code, result = _run_cli(self.base + (["--previous-state", previous] if previous is not None else []))
        self.assertEqual(code, expected, result)
        self.assertEqual(snapshot(), before)
        return result

    def test_reset_outputs_and_separate_root(self):
        packet = "out/workflow/task-packets/"
        work = "out/workflow/work/WS-01/attempt-1/"
        paths = [
            packet + "index.json",
            packet + "WS-01.task-packet.json",
            work + "task-result.json",
            work + "task-review.json",
        ]
        for name in paths:
            write_json_create(self.root / name, {"previous": True})
        self.assertNotIn("revisionOutputs", self.check(previous=None))
        report = self.check()["revisionOutputs"]
        self.assertEqual(report["candidateHash"], canonical_digest(self.manifest))
        self.assertEqual(report["stateSha256"], sha256_hex(self.path.read_bytes()))
        self.assertFalse(report["authorityClaimed"])
        self.assertEqual(report["unassessedEvidenceIds"], ["EV-02"])
        self.assertEqual([row["path"] for row in report["conflicts"]], sorted(paths))
        self.manifest["package"]["artifactRoot"] = "new"
        self.assertEqual(self.check()["revisionOutputs"]["conflicts"], [])
        write_json_create(self.root / "ev/1.json", {"previous": True})
        self.assertEqual([x["path"] for x in self.check()["revisionOutputs"]["conflicts"]], ["ev/1.json"])

    def test_recorded_result_even_when_file_is_absent(self):
        state = json.loads(self.path.read_bytes())
        task = state["tasks"][0]
        self.manifest["workstreams"][0]["artifactPaths"] = task["artifactPaths"]
        name = task["artifactPaths"]["result"].replace("{attempt}", "1")
        write_json_create(self.root / name, {"previous": True})
        task.update(status="VERIFYING", attempt=1, result=artifact_identity(self.root, name, {"previous": True}))
        _write_canonical_fixture(self.path, state)
        (self.root / name).unlink()
        (conflict,) = self.check()["revisionOutputs"]["conflicts"]
        self.assertTrue(conflict["retained"])
        self.assertFalse(conflict["exists"])

    def test_foreign_root_never_selects_an_operation(self):
        state = json.loads(self.path.read_bytes())
        state["packageRoot"] = ".."
        _write_canonical_fixture(self.path, state)
        with patch.object(adoption_paths, "StorageOperation", wraps=StorageOperation) as opened:
            self.check(expected=2)
            self.assertEqual([c.args[0] for c in opened.call_args_list], [self.root])

    def test_foreign_package_and_non_relative_state(self):
        with patch.object(Path, "stat") as stat, self.assertRaises(LifecycleError):
            adoption_paths.revision_outputs(self.manifest, "/absolute")
        stat.assert_not_called()
        self.check(previous="../run.state.json", expected=2)
        self.manifest["package"]["id"] = "another"
        self.check(expected=2)

    def test_output_link_is_not_followed(self):
        try:
            (self.root / "out").symlink_to(self.root, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self.check(expected=2)

    def test_bounded_history_and_output_inventory(self):
        with patch.object(adoption_paths, "_MAX_NAMES", 2):
            self.assertEqual(self.check(expected=2)["code"], "revision-output-limit")
            history = [{"tasks": [{"result": {"path": "previous"}}]}] * 3
            with (
                patch.object(adoption_paths, "historical_snapshots", return_value=history),
                self.assertRaisesRegex(LifecycleError, "inventory exceeds"),
            ):
                adoption_paths.revision_outputs(self.manifest, self.path.name)
        with patch.object(adoption_paths, "_MAX_BYTES", 8):
            self.assertEqual(self.check(expected=2)["code"], "revision-output-limit")

    def test_order_and_streaming_with_multiple_tasks(self):
        self.manifest["workstreams"].insert(0, {"id": "WS-02"})
        with patch.object(adoption_paths, "output_path_exists", return_value=True):
            rows = adoption_paths.revision_outputs(self.manifest, self.path.name)["conflicts"]
        keys = [(r["kind"], r["path"]) for r in rows]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), 8)
        self.manifest["workstreams"][1]["id"] = "invalid/path"
        with patch.object(adoption_paths, "_MAX_BYTES", 8), self.assertRaises(LifecycleError) as error:
            adoption_paths.revision_outputs(self.manifest, self.path.name)
        self.assertEqual(error.exception.code, "revision-output-limit")
