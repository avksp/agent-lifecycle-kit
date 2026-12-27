import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.live_hosts import claude_code_harness, codex_harness

from agent_lifecycle.host_protocol.usage_normalizers import MAX_USAGE_ARTIFACT_BYTES


class ClaudeCodexProcessCaptureTests(unittest.TestCase):
    def test_model_capture(self) -> None:
        for host in (claude_code_harness, codex_harness):
            capture = host.run_command_capture
            with self.subTest(host=host.HOST):
                result = capture([sys.executable, "-c", "print('ok')"])
                self.assertEqual((result.returncode, result.stdout, result.process_started), (0, "ok\n", True))
                failed = capture(
                    [sys.executable, "-c", "import sys; print('usage'); print('detail', file=sys.stderr); sys.exit(17)"]
                )
                self.assertEqual(
                    (failed.returncode, failed.stdout, failed.stderr, failed.process_started), (17, "", "", True)
                )
                missing = capture([str(Path(sys.executable).parent / "absent-alk-test-binary")])
                self.assertFalse(missing.process_started)
                self.assertNotEqual(missing.returncode, 0)
                with patch.object(host, "run_direct_command") as run:
                    cwd = None if host is codex_harness else Path("example")
                    if cwd is None:
                        capture(["synthetic"])
                    else:
                        capture(["synthetic"], cwd)
                    run.assert_called_once_with(["synthetic"], cwd, 600.0, max_output_bytes=MAX_USAGE_ARTIFACT_BYTES)
