from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_lifecycle.adapter_sessions.external_check import (
    load_external_check_profile,
    run_external_check,
)
from agent_lifecycle.contracts import LifecycleError

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/quality/fixtures/external-checks"


class ExternalCheckAdapterTests(unittest.TestCase):
    def test_source_snapshot_and_summary_use_the_checkout_index(self) -> None:
        from agent_lifecycle.adapter_sessions.external_check import _source_snapshot
        from agent_lifecycle.reporting import build_change_summary_receipt

        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=True):
            root = Path(tmp) / "repo"
            root.mkdir()

            def git(*args: str) -> None:
                subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

            git("init", "-q")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "base.txt").write_bytes(b"base\n")
            git("add", "base.txt")
            git("commit", "-qm", "baseline")
            (root / "new.txt").write_bytes(b"staged\n")
            git("add", "new.txt")
            (root / "new.txt").unlink()  # Only the checkout index still lists this path.

            snapshot = _source_snapshot(root, None)
            summary = build_change_summary_receipt(project_root=root, staged=True)
            self.assertEqual(summary["added"], 1)
            with patch.dict(os.environ, {"GIT_INDEX_FILE": str(Path(tmp) / "other-index")}):
                with self.subTest(view="snapshot"):
                    self.assertEqual(_source_snapshot(root, None), snapshot)
                with self.subTest(view="summary"):
                    self.assertEqual(build_change_summary_receipt(project_root=root, staged=True), summary)

    def test_missing_executable_is_unavailable_without_starting_a_process(self) -> None:
        runner = Mock()
        result = run_external_check(
            project_root=ROOT,
            profile_path=FIXTURES / "missing-executable.v1.json",
            plan_digest="1" * 64,
            plan_lock_digest="2" * 64,
            operation_id="missing-tool-op",
            check_id="import-boundaries",
            process_runner=runner,
        )

        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertFalse(result["audit"]["blockingEligible"])
        runner.assert_not_called()

    def test_profile_rejects_command_string_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            profile = json.loads((FIXTURES / "missing-executable.v1.json").read_text(encoding="utf-8"))
            profile["argv"] = ["alk-no-such-external-check && touch owned"]
            path.write_text(json.dumps(profile), encoding="utf-8")

            with self.assertRaises(LifecycleError) as raised:
                load_external_check_profile(path)

        self.assertEqual(raised.exception.code, "external-check-profile-invalid")

    def test_process_result_is_bound_to_current_source_and_plan(self) -> None:
        profile = json.loads((FIXTURES / "json-check.v1.json").read_text(encoding="utf-8"))
        profile["executable"] = sys.executable
        profile["argv"] = [
            sys.executable,
            "-c",
            "import json; print(json.dumps({'status': 'PASS', 'findings': []}))",
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "json.json"
            path.write_text(json.dumps(profile), encoding="utf-8")
            with patch.dict("os.environ", {"PATH": os.environ.get("PATH", "")}, clear=True):
                result = run_external_check(
                    project_root=ROOT,
                    profile_path=path,
                    plan_digest="3" * 64,
                    plan_lock_digest="4" * 64,
                    operation_id="clean-tool-op",
                    check_id="import-boundaries",
                )

        self.assertEqual(result["result"]["planDigest"], "3" * 64)
        self.assertEqual(result["result"]["planLockDigest"], "4" * 64)
        self.assertEqual(result["result"]["sourceSnapshot"], result["descriptor"]["sourceSnapshot"])
        self.assertNotIn("stdout", result["result"])

    def test_source_drift_after_process_is_not_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text("[project]\nname = 'fixture'\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", "pyproject.toml"], cwd=root, check=True)
            subprocess.run(
                ["git", "-c", "user.name=ALK", "-c", "user.email=alk@example.invalid", "commit", "-qm", "base"],
                cwd=root,
                check=True,
            )
            profile = json.loads((FIXTURES / "json-check.v1.json").read_text(encoding="utf-8"))
            profile["executable"] = sys.executable
            profile["argv"] = [sys.executable, "-c", "print('{}')"]
            profile_path = root / "profile.json"
            profile_path.write_text(json.dumps(profile), encoding="utf-8")

            def runner(*_args: object, **_kwargs: object) -> dict[str, object]:
                (root / "generated.py").write_text("changed = True\n", encoding="utf-8")
                return {
                    "status": "PASS",
                    "processStarted": True,
                    "timedOut": False,
                    "outputLimitExceeded": False,
                    "cleanup": {"status": "PASS"},
                    "exitCode": 0,
                    "stdout": "{}",
                    "stderr": "",
                }

            result = run_external_check(
                project_root=root,
                profile_path=profile_path,
                plan_digest="5" * 64,
                plan_lock_digest="6" * 64,
                operation_id="drift-op",
                check_id="import-boundaries",
                process_runner=runner,
            )

        self.assertEqual(result["status"], "FAIL")
        self.assertIn({"code": "external-check-source-drift"}, result["result"]["blockers"])
        self.assertFalse(result["audit"]["blockingEligible"])

    def test_child_env_is_bounded_by_the_strict_allowlist_even_when_a_profile_allows_more(self) -> None:
        # SEC-02: a profile may only narrow the strict external-command allowlist, never widen it.
        profile = json.loads((FIXTURES / "json-check.v1.json").read_text(encoding="utf-8"))
        profile["executable"] = sys.executable
        profile["argv"] = [sys.executable, "-c", "pass"]
        profile["environment"]["allow"] = ["PATH", "HOME", "LEAKED_SECRET_TOKEN"]
        runner = Mock(
            return_value={
                "status": "PASS",
                "processStarted": True,
                "timedOut": False,
                "outputLimitExceeded": False,
                "cleanup": {"status": "PASS"},
                "exitCode": 0,
                "stdout": '{"status": "PASS", "findings": []}',
                "stderr": "",
            }
        )
        inherited = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_text(json.dumps(profile), encoding="utf-8")
            with patch.dict("os.environ", {**inherited, "LEAKED_SECRET_TOKEN": "leaked-" + "value"}, clear=True):
                run_external_check(
                    project_root=ROOT,
                    profile_path=path,
                    plan_digest="7" * 64,
                    plan_lock_digest="8" * 64,
                    operation_id="env-bounded-op",
                    check_id="import-boundaries",
                    process_runner=runner,
                )

        runner.assert_called_once()
        self.assertEqual(runner.call_args.kwargs["env"], inherited)

    def test_profile_listed_locale_xdg_and_non_ascii_proxy_names_stay_excluded(self) -> None:
        # F-3: LC_/XDG_ are explicit allowlists and proxy names fold ASCII case only, so even a
        # profile that lists LC_PROBE, XDG_SECRET or "HTTP\u017f_PROXY" cannot widen the child env.
        proxy_name = "HTTP_PROXY" if os.name == "nt" else "http_proxy"
        profile = json.loads((FIXTURES / "json-check.v1.json").read_text(encoding="utf-8"))
        profile["executable"] = sys.executable
        profile["argv"] = [sys.executable, "-c", "pass"]
        profile["environment"]["allow"] = ["PATH", "LC_PROBE", "XDG_SECRET", "HTTP\u017f_PROXY", "LC_ALL", "XDG_RUNTIME_DIR", proxy_name]
        runner = Mock(
            return_value={
                "status": "PASS",
                "processStarted": True,
                "timedOut": False,
                "outputLimitExceeded": False,
                "cleanup": {"status": "PASS"},
                "exitCode": 0,
                "stdout": '{"status": "PASS", "findings": []}',
                "stderr": "",
            }
        )
        inherited = {
            "PATH": os.environ.get("PATH", ""),
            "LC_PROBE": "leaked-" + "value",
            "XDG_SECRET": "leaked-" + "value",
            "HTTP\u017f_PROXY": "http://evil:3128",
            "LC_ALL": "C",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "http_proxy": "http://proxy:3128",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_text(json.dumps(profile), encoding="utf-8")
            with patch.dict("os.environ", inherited, clear=True):
                run_external_check(
                    project_root=ROOT,
                    profile_path=path,
                    plan_digest="7" * 64,
                    plan_lock_digest="8" * 64,
                    operation_id="env-allowlist-op",
                    check_id="import-boundaries",
                    process_runner=runner,
                )

        runner.assert_called_once()
        self.assertEqual(
            runner.call_args.kwargs["env"],
            {"PATH": inherited["PATH"], "LC_ALL": "C", "XDG_RUNTIME_DIR": "/run/user/1000", proxy_name: inherited["http_proxy"]},
        )


if __name__ == "__main__":
    unittest.main()
