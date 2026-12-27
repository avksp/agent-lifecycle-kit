from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.adapter_sessions.process import run_process
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.host_protocol import HostOperationRequest
from tests.adapters import test_gemini_cli_runner, test_kimi_code_runner, test_qwen_code_runner
from tools.live_hosts.common import run_direct_command

RUNNERS = (test_gemini_cli_runner, test_kimi_code_runner, test_qwen_code_runner)
TRANSPORT = "agent_lifecycle.adapter_sessions.process.run_process"
SUCCESS = {
    "status": "PASS",
    "exitCode": 0,
    "processStarted": True,
    "timedOut": False,
    "cancelled": False,
    "outputLimitExceeded": False,
    "blockers": [],
    "cleanup": {"status": "PASS", "directChildExited": True, "knownDescendantsGone": True},
    "stdout": "private output\r\n",
    "stderr": "private error",
}


class DirectRunnerProcessGroupTests(unittest.TestCase):
    def test_verified_capture_and_transport_arguments(self) -> None:
        for runner in RUNNERS:
            module = runner._load_runner()
            command = ["synthetic", "--model", "example"]
            cwd = Path("example")
            with self.subTest(host=module.HOST), patch(TRANSPORT, return_value=SUCCESS) as transport:
                result = module._run_command(command, cwd, 2.5)
                transport.assert_called_once()
                self.assertEqual(transport.call_args.args, (command,))
                kwargs = transport.call_args.kwargs
                self.assertEqual(kwargs["cwd"], cwd)
                self.assertEqual(kwargs["timeout_seconds"], 2.5)
                self.assertEqual(kwargs["max_output_bytes"], 2 * module._USAGE_NORMALIZER.max_artifact_bytes + 65536)
                self.assertIs(kwargs["strict_utf8"], True)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "private output\n")
                self.assertEqual(result.stderr, "private error")
                self.assertIsNone(result.process_receipt)

    def test_normalized_utf8_bound_with_stderr(self) -> None:
        for suffix, code in (("", 0), ("x", 124)):
            capture = SUCCESS | {"stdout": "\ufffd\r\n" + suffix, "stderr": "warning\r"}
            with self.subTest(suffix=suffix), patch(TRANSPORT, return_value=capture):
                result = run_direct_command(["synthetic"], None, 5, max_output_bytes=4)
                self.assertEqual(result.returncode, code)
                self.assertEqual((result.stdout, result.stderr), ("", "") if code else ("\ufffd\n", "warning\n"))

    def test_real_mixed_streams_at_transport_and_stdout_bounds(self) -> None:
        for stdout, expected in ((b"\r\n" * 4, "\n" * 4), ("\ufffd\r\n".encode(), "\ufffd\n"), (b"abcde", "")):
            command = [
                sys.executable,
                "-c",
                f"import sys; sys.stdout.buffer.write({stdout!r}); sys.stderr.buffer.write(b'w' * 65536)",
            ]
            with self.subTest(stdout=stdout):
                result = run_direct_command(command, None, 5, max_output_bytes=4)
                self.assertEqual(result.returncode, 0 if expected else 124)
                self.assertEqual(result.stdout, expected)
                self.assertEqual(result.stderr, "w" * 65536 if expected else "")

    def test_real_invalid_utf8_discards_both_streams_only_in_strict_mode(self) -> None:
        usage = b'{"type":"result","text":"private","usage":{"input_tokens":12,"output_tokens":4,"total_tokens":16}}'
        for stdout, stderr in ((usage.replace(b"private", b"private\xff"), b"private"), (usage, b"private\xe2")):
            command = [
                sys.executable,
                "-c",
                f"import sys; sys.stdout.buffer.write({stdout!r}); sys.stderr.buffer.write({stderr!r})",
            ]
            with self.subTest(stream="stdout" if b"\xff" in stdout else "stderr"):
                default = run_process(command, env=dict(os.environ), timeout_seconds=5)
                self.assertEqual(default["status"], "PASS")
                self.assertEqual(default["stdout"], stdout.decode(errors="replace"))
                self.assertEqual(default["stderr"], stderr.decode(errors="replace"))
                strict = run_process(command, env=dict(os.environ), timeout_seconds=5, strict_utf8=True)
                self.assertEqual(strict["status"], "FAIL")
                self.assertEqual(strict["blockers"], [{"code": "adapter-process-invalid-utf8"}])
                self.assertEqual(strict["processReceipt"]["blockers"], strict["blockers"])
                self.assertEqual(strict["processReceipt"].keys(), default["processReceipt"].keys())
                for key in ("stdout", "stderr", "stdoutTail", "stderrTail"):
                    self.assertEqual(strict[key], "")
                self.assertNotIn("private", repr(strict))
                self.assertNotIn("can't decode byte", repr(strict))
                result = run_direct_command(command, None, 5, max_output_bytes=1024)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (124, "", ""))

    def test_failed_transport_discards_captures_before_usage_parsing(self) -> None:
        request = HostOperationRequest(
            operation_id="direct-test", capability="launch", inputs={}, outputs=[], constraints={}
        ).to_json()
        for runner in RUNNERS:
            module = runner._load_runner()
            for changes, expected in (
                ({"status": "BLOCKED", "cleanup": {"status": "BLOCKED"}}, 124),
                ({"cleanup": None}, 124),
                ({"cleanup": {**SUCCESS["cleanup"], "knownDescendantsGone": False}}, 124),
                ({"status": "FAIL", "outputLimitExceeded": True}, 124),
                ({"status": "FAIL", "blockers": [{"code": "adapter-process-invalid-utf8"}]}, 124),
                ({"stdout": "é" * 8 + "x"}, 124),
                ({"outputLimitExceeded": True}, 124),
                ({"timedOut": True}, 124),
                ({"timedOut": True, "exitCode": -15}, 124),
                ({"status": "FAIL", "exitCode": None, "processStarted": False}, 124),
                ({"status": "FAIL", "exitCode": 17}, 17),
            ):
                with self.subTest(host=module.HOST, changes=changes), patch(TRANSPORT, return_value=SUCCESS | changes):
                    with patch.object(module, "_USAGE_NORMALIZER") as normalizer:
                        normalizer.max_artifact_bytes = 16
                        result = module._run_command(["synthetic"], None, 1)
                        self.assertEqual((result.returncode, result.stdout, result.stderr), (expected, "", ""))
                        self.assertIs(result.process_started, changes.get("processStarted", True))
                        self.assertIsNone(result.process_receipt)
                        with self.assertRaises(LifecycleError) as raised:
                            module.run_operation(request)
                        normalizer.parse_usage.assert_not_called()
                    self.assertEqual(raised.exception.code, f"{module.HOST}-live-invocation-failed")
