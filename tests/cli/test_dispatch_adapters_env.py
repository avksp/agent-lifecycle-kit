from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.adapter_sessions.external_jobs import external_job_attempt_path
from agent_lifecycle.cli.dispatch_adapters import dispatch_adapters
from agent_lifecycle.contracts.env_allowlist import external_command_env, is_external_command_env_allowed
from agent_lifecycle.contracts.external_job_schemas import build_external_job_request

# SEC-02: only the strict allowlist may reach the child process of an external job.
# The value is assembled at runtime so tracked sources never carry a sensitive literal.
LEAKED_VALUE = "leaked-" + "value"
LEAKED = {"LEAKED_SECRET_TOKEN": LEAKED_VALUE}
INHERITED = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "https_proxy": "http://proxy:3128"}
# Windows os.environ uppercases keys. The plain mapping tests use their original spellings.
PROCESS_INHERITED = {name.upper() if os.name == "nt" else name: value for name, value in INHERITED.items()}
PROBE_SOURCE = "import json, os; print(json.dumps(sorted(dict(os.environ).items())))"


class ExternalCommandAllowlistTests(unittest.TestCase):
    def test_only_allowlisted_names_are_selected(self) -> None:
        source = {
            **INHERITED,
            "NO_PROXY": "localhost",
            "LC_ALL": "C",
            "XDG_CACHE_HOME": "/cache",
            "USER": "op",
            "TMPDIR": "/tmp",
            **LEAKED,
            "ALK_API_KEY": LEAKED_VALUE,
            "PYTHONPATH": "src",
        }
        self.assertEqual(
            external_command_env(source),
            {name: value for name, value in source.items() if name not in {*LEAKED, "ALK_API_KEY", "PYTHONPATH"}},
        )
        for name in ("", "A=B", "PATH\x00"):
            self.assertFalse(is_external_command_env_allowed(name), name)

    def test_locale_and_xdg_families_are_an_explicit_allowlist(self) -> None:
        # F-3: no prefix matching, so a profile or environment cannot smuggle arbitrary names
        # through the LC_/XDG_ families, and proxy names fold ASCII case only.
        source = {
            "LC_PROBE": "1",
            "XDG_SECRET": "leaked-" + "value",
            "LC_ALL": "C",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "http_proxy": "http://proxy:3128",
            "HTTP\u017f_PROXY": "http://evil:3128",
            "htt\u0142_proxy": "http://evil:3128",
            "LANG\u0301": "C",
        }
        self.assertEqual(
            external_command_env(source),
            {"LC_ALL": "C", "XDG_RUNTIME_DIR": "/run/user/1000", "http_proxy": "http://proxy:3128"},
        )
        for name in ("LC_PROBE", "XDG_SECRET", "HTTP\u017f_PROXY", "LC_", "XDG_", "LC_MESSAGES_EXTRA", "XDG_SESSION"):
            self.assertFalse(is_external_command_env_allowed(name), name)
        for name in ("LC_ALL", "XDG_RUNTIME_DIR", "http_proxy", "HTTPS_PROXY", "no_proxy", "LANGUAGE"):
            self.assertTrue(is_external_command_env_allowed(name), name)


class ExternalJobEnvironmentTests(unittest.TestCase):
    def test_dispatch_hands_only_allowlisted_env_to_the_job_runner(self) -> None:
        request = _request()
        with tempfile.TemporaryDirectory() as directory:
            args = _args(Path(directory), request, [sys.executable, "-c", "pass"])
            with patch.dict(os.environ, {**LEAKED, **INHERITED}, clear=True), patch(
                "agent_lifecycle.adapter_sessions.external_jobs.run_external_job", return_value={"status": "PASS"}
            ) as run:
                self.assertEqual(dispatch_adapters(args), {"status": "PASS"})

        self.assertEqual(run.call_args.kwargs["env"], PROCESS_INHERITED)

    def test_child_process_never_sees_leaked_secret(self) -> None:
        request = _request()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_root = root / "jobs"
            args = _args(root, request, [sys.executable, "-c", PROBE_SOURCE], job_root=job_root)
            with patch.dict(os.environ, {**LEAKED, **INHERITED}, clear=True):
                payload = dispatch_adapters(args)
            attempt_root = external_job_attempt_path(request, job_root=job_root)
            child_env = dict(json.loads((attempt_root / "response.stdout").read_text(encoding="utf-8")))

        self.assertEqual(payload["jobStatus"]["state"], "SUCCEEDED", payload["jobStatus"])
        self.assertNotIn("LEAKED_SECRET_TOKEN", child_env)
        self.assertEqual({name: child_env[name] for name in PROCESS_INHERITED}, PROCESS_INHERITED)
        # The job runner's own artifact locator is still delivered alongside the allowlist.
        self.assertEqual(child_env["ALK_EXTERNAL_JOB_ARTIFACT_DIR"], str((attempt_root / "artifacts").resolve()))


def _request() -> dict:
    return build_external_job_request(
        job_id="env-probe",
        attempt=1,
        parent_job_id=None,
        parent_attempt=None,
        parent_request_digest=None,
        adapter_id="synthetic",
        operation="review",
        execution_kind="PROCESS",
        descriptor_digest="1" * 64,
        plan_digest="2" * 64,
        plan_lock_digest="3" * 64,
        source_revision="0123456789abcdef",
        source_snapshot_digest="4" * 64,
        limits={
            "maxWallSeconds": 60,
            "maxAttempts": 3,
            "maxOutputBytes": 65536,
            "maxArtifactBytes": 262144,
            "maxArtifacts": 8,
            "maxCostMicros": 1_000_000,
            "maxReportedTokens": 10_000,
            "cancelGraceSeconds": 2,
        },
    )


def _args(root: Path, request: dict, argv: list[str], *, job_root: Path | None = None) -> argparse.Namespace:
    request_path = root / "request.json"
    request_path.write_text(json.dumps(request), encoding="utf-8")
    return argparse.Namespace(
        command="adapter",
        adapter_command="external-job",
        external_job_command="run",
        request=str(request_path),
        job_root=str(job_root) if job_root is not None else None,
        argv=argv,
        child_request=[],
        cwd=str(root),
        verdict="PASS",
        incomplete=False,
        cost_micros=0,
        reported_tokens=0,
        recover_existing=False,
        out=None,
    )


if __name__ == "__main__":
    unittest.main()
