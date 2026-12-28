from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.cli.bash_preflight import check_bash
from agent_lifecycle.contracts import LifecycleError, sha256_hex
from tests.cli.helpers import _run_cli
from tests.cli.test_artifact_authoring_commands import _write_draft
from tests.cli.test_plan_review_admission import ReviewAdmissionFixture, write_json


class BashPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def check(self, *commands: str) -> dict[str, bytes]:
        return check_bash(self.root, {"validation": {"commands": list(commands)}}, time.monotonic() + 0.9)

    def test_other_commands_do_not_need_bash(self) -> None:
        with patch("subprocess.run", side_effect=AssertionError):
            self.assertEqual(self.check("python -m unittest", "bashful test"), {})

    @unittest.skipUnless(os.name == "posix" and Path("/bin/bash").exists(), "requires system Bash")
    def test_parse_only_and_no_environment_startup(self) -> None:
        marker = self.root / "marker"
        command = f'touch "{marker}"'
        script = self.root / "check file.sh"
        script.write_text(command)
        with patch.dict(os.environ, BASH_ENV=str(script), PATH=str(self.root)):
            self.assertEqual(
                self.check(f"bash -c '{command}'", 'bash -c "true"', "/bin/bash -- './check file.sh'"),
                {script.name: script.read_bytes()},
            )
        self.assertFalse(marker.exists())

    def test_invalid_or_unavailable_cannot_publish(self) -> None:
        path, manifest = _write_draft(self.root)
        with chdir(self.root):
            for command in ['bash -c "if then"', "bash ./missing.sh", "bash -c 'true"]:
                manifest["validation"]["commands"] = [command]
                write_json(path, manifest)
                for action, extra in (("verify", []), ("freeze-prepare", ["--out", "candidate/plan"])):
                    with self.subTest(command=command, action=action):
                        code, report = _run_cli(["plan", action, "--manifest", "plan/plan.manifest.json", *extra])
                        self.assertEqual(code, 2, report)
                        self.assertTrue(report["code"].startswith("plan-bash-"), report)
                        self.assertNotIn("missing.sh", json.dumps(report))
                        self.assertFalse((self.root / "candidate").exists())

    def test_unsupported_forms_and_limits(self) -> None:
        for command in (
            "bash",
            "bash -c",
            'bash -c "$value"',
            "bash -c 'true' extra",
            "bash ../outside",
            "bash -c 'a\x00b'",
            "bash -c 'true",
            "bash -c 'true' | cat",
        ):
            with self.subTest(command=command), self.assertRaises(LifecycleError):
                self.check(command)
        with self.assertRaises(LifecycleError):
            self.check("bash -c '" + "x" * 131073 + "'")

    @unittest.skipUnless(os.name == "posix", "requires POSIX files")
    def test_fifo_symlink_and_total_read_cap(self) -> None:
        os.mkfifo(self.root / "pipe")
        (self.root / "target").write_bytes(b" " * 65537)
        (self.root / "link").symlink_to("target")
        for commands in [("bash pipe",), ("bash link",), ("bash -c '" + " " * 65536 + "'", "bash target")]:
            with self.assertRaises(LifecycleError):
                self.check(*commands)

    @unittest.skipUnless(os.name == "posix" and Path("/bin/bash").exists(), "requires system Bash")
    def test_script_must_match_both_inventories_and_remain_current_at_lock(self) -> None:
        script = self.root / "check.sh"
        script.write_bytes(b"true\n")

        def draft(root):
            path, manifest = _write_draft(root)
            manifest["validation"]["commands"] = ["bash ./check.sh"]
            return path, manifest

        with patch("tests.cli.test_plan_review_admission._write_draft", draft):
            f = ReviewAdmissionFixture(self.root)
        original = script.read_bytes()
        for contents in (None, b"true # changed\n", original):
            if contents is not None:
                script.write_bytes(contents)
                f.request["requiredInputs"] = [
                    {"path": script.name, "bytes": len(contents), "sha256": sha256_hex(contents)}
                ]
                write_json(f.root / "request.json", f.request)
            code, result = f.preflight()
            if contents != original:
                self.assertEqual((code, result["code"]), (2, "review-preflight-script-drift"))
                self.assertFalse((self.root / "work/preflight.json").exists())
            else:
                self.assertEqual((code, result["status"]), (0, "READY"))
        script.write_bytes(b"false\n")
        code, result = f.lock(strict=True, packet_hash=f.packet_hash)
        self.assertEqual((code, result["code"]), (2, "review-preflight-script-drift"))
        self.assertFalse((self.root / f.manifest).with_name("plan.lock.json").exists())

    @unittest.skipUnless(os.name == "posix", "requires POSIX")
    def test_missing_interpreter_and_timeout_are_typed(self) -> None:
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("bash", 0.1)):
            with patch("subprocess.run", side_effect=error), self.assertRaises(LifecycleError):
                self.check("bash -c true")
        with self.assertRaises(LifecycleError):
            check_bash(self.root, {"validation": {"commands": ["bash -c true"]}}, time.monotonic() - 1)

    def test_library_verification_stays_command_free(self) -> None:
        from agent_lifecycle.planning.verification import build_plan_verification

        path, manifest = _write_draft(self.root)
        manifest["validation"]["commands"] = ["bash -c 'true'"]
        with patch("subprocess.run", side_effect=AssertionError):
            result = build_plan_verification(manifest, manifest_path=path, repository_root=self.root)
        self.assertFalse(result["executedCommands"])
        self.assertEqual(result["status"], "PASS")

    @unittest.skipUnless(os.name == "posix", "requires POSIX")
    def test_budget_is_shared_and_bounds_the_next_read(self) -> None:
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as invoked:
            with self.assertRaises(LifecycleError):
                self.check(*(["bash -c 'true'"] * 17))
            self.assertEqual(invoked.call_count, 16)
            with patch("agent_lifecycle.cli.bash_preflight.read_stable_repository_file", return_value=b"x") as read:
                self.check("bash -c 'true'", "bash script.sh")
                self.assertEqual(read.call_args.kwargs["max_bytes"], 128 * 1024 - 4)

    def test_public_parameters(self) -> None:
        from inspect import signature

        from agent_lifecycle.cli import plan_lock_commands as lock

        for function, names in (
            (lock.prepare_freeze_candidate, "manifest_path output_path repository_root"),
            (
                lock.prepare_review_preflight,
                "manifest_path preparation_path packet_path request_path output_path repository_root",
            ),
            (lock.create_reviewed_plan_lock, "manifest_path review_path repository_root review_preflight_path"),
        ):
            self.assertEqual(list(signature(function).parameters), names.split())

    @unittest.skipUnless(os.name == "posix", "requires POSIX")
    def test_shared_process_deadline_reserves_cleanup(self) -> None:
        with patch("agent_lifecycle.cli.bash_preflight.time.monotonic", return_value=0) as clock:

            def run(*_args, **_kwargs):
                clock.return_value += 0.5
                return subprocess.CompletedProcess([], 0)

            with patch("subprocess.run", side_effect=run) as invoke, self.assertRaises(LifecycleError):
                self.check("bash -c true", "bash -c true")
            self.assertEqual([c.kwargs["timeout"] for c in invoke.call_args_list], [0.75, 0.25])

    @unittest.skipUnless(os.name == "posix" and Path("/bin/bash").exists(), "requires system Bash")
    def test_plus_option_requires_explicit_path_or_separator(self) -> None:
        (self.root / "+x").write_bytes(b"true")
        with self.assertRaises(LifecycleError):
            self.check("bash +x")
        self.assertEqual(self.check("bash ./+x", "bash -- +x"), {"+x": b"true"})
