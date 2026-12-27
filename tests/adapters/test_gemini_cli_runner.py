from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from tools.live_hosts.common import CommandResult  # noqa: E402

from agent_lifecycle.contracts import LifecycleError, canonical_digest  # noqa: E402
from agent_lifecycle.host_protocol import HostOperationReceipt, HostOperationRequest  # noqa: E402

RUNNER = ROOT / "adapters/gemini-cli/runner.py"


class GeminiCliRunnerTests(unittest.TestCase):
    def test_run_operation_returns_normalized_host_receipt(self) -> None:
        module = _load_runner()
        calls: list[tuple[list[str], Path | None, float]] = []

        def fake_runner(command: list[str], cwd: Path | None, timeout_seconds: float) -> CommandResult:
            calls.append((command, cwd, timeout_seconds))
            stdout = "\n".join(
                [
                    json.dumps({"type": "system", "session_id": "runner-session", "model": "GLM-5.2"}),
                    json.dumps(
                        {
                            "type": "result",
                            "duration_ms": 200,
                            "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16},
                        }
                    ),
                ]
            )
            return CommandResult(returncode=0, stdout=stdout, stderr="", wall_seconds=0.2)

        with tempfile.TemporaryDirectory() as tmp:
            request = HostOperationRequest(
                operation_id="gemini-runner-test",
                capability="launch",
                inputs={},
                outputs=[],
                constraints={"model": "glm-5.2"},
                model_route={"modelClass": "standard-code", "decisionDigest": "b" * 64},
            ).to_json()

            receipt = module.run_operation(request, cwd=tmp, timeout_seconds=30, command_runner=fake_runner)

            request["constraints"] = {}
            request["inputs"] = {"providerModel": "input-model", "fallbackModel": "input-fallback"}
            module.run_operation(request, cwd=tmp, timeout_seconds=30, command_runner=fake_runner)

        parsed = HostOperationReceipt.from_json(receipt)
        self.assertEqual(parsed.operation_id, "gemini-runner-test")
        self.assertEqual(parsed.capability, "launch")
        self.assertEqual(parsed.status, "PASS")
        self.assertEqual(parsed.usage["billableTokens"], 16)
        self.assertEqual(parsed.usage["sessionId"], "runner-session")
        sidecar = parsed.outputs[0]["modelUsageReceipt"]
        self.assertEqual(sidecar["schemaVersion"], "agent-lifecycle-model-usage-receipt.v1")
        self.assertEqual(sidecar["attestation"], {"source": "fixture", "status": "ESTIMATED", "acceptedForS1S2": False})
        self.assertEqual(sidecar["normalizer"]["status"], "FIXTURE_ONLY")
        self.assertNotIn("path", sidecar["sourceArtifact"])
        self.assertEqual(calls[0][0][calls[0][0].index("--model") + 1], "glm-5.2")
        self.assertIn("--skip-trust", calls[0][0])
        self.assertIn("--approval-mode", calls[0][0])
        self.assertNotIn("--safe-mode", calls[0][0])
        self.assertEqual(calls[0][2], 30)
        self.assertNotIn("--model", calls[1][0])

    def test_direct_usage(self) -> None:
        run_direct_usage_regression(self, _load_runner())


def run_direct_usage_regression(case, module):
    request = HostOperationRequest(
        operation_id="direct-usage",
        capability="launch",
        inputs={},
        outputs=[],
        constraints={},
        model_route={"modelClass": "standard-code", "decisionDigest": "b" * 64},
    ).to_json()

    def run(stdout, code=0):
        return module.run_operation(
            request,
            command_runner=lambda *_: CommandResult(returncode=code, stdout=stdout, stderr="", wall_seconds=0.25),
        )

    for counters, expected in (
        (None, {}),
        ({}, {}),
        ({"input_tokens": 0}, {"inputTokens": 0}),
        ({"output_tokens": 7}, {"outputTokens": 7}),
        ({"total_tokens": 19}, {"billableTokens": 19}),
    ):
        with case.subTest(counters=counters):
            event = {"type": "result", "status": "success", "session_id": "fixture-1"}
            if counters is not None:
                event["usage"] = counters
            receipt = run(json.dumps(event))
            case.assertEqual(receipt["status"], "PASS")
            case.assertEqual(receipt["usage"]["wallSeconds"], 0.25)
            case.assertEqual(receipt["usage"]["sessionId"], "fixture-1")
            output = receipt["outputs"][0]
            case.assertTrue(output["usageWarnings"])
            sidecar = output["modelUsageReceipt"]
            case.assertFalse(sidecar["normalizer"]["acceptedForS1S2"])
            case.assertEqual(
                sidecar["receiptDigest"], canonical_digest({k: v for k, v in sidecar.items() if k != "receiptDigest"})
            )
            for usage in (receipt["usage"], sidecar["usage"]):
                case.assertEqual({k: v for k, v in usage.items() if k.endswith("Tokens")}, expected)
                case.assertNotIn("cumulativeContextBytes", usage)
    first = {"type": "message", "usage": {"input_tokens": 12, "output_tokens": 9}}
    last = {"type": "result", "usage": {"outputTokens": 0, "contextBytes": 0}}
    stream = chr(10).join(map(json.dumps, [first, last]))
    receipt = run(stream)
    output = receipt["outputs"][0]
    sidecar = output["modelUsageReceipt"]
    case.assertEqual(
        sidecar["receiptDigest"], canonical_digest({k: v for k, v in sidecar.items() if k != "receiptDigest"})
    )
    case.assertEqual(output["usageWarnings"][0]["missingCounters"], ["billableTokens"])
    for usage in (receipt["usage"], sidecar["usage"]):
        case.assertEqual(usage["inputTokens"], 12)
        case.assertEqual(usage["outputTokens"], 0)
        case.assertEqual(usage["cumulativeContextBytes"], 0)
        case.assertNotIn("billableTokens", usage)
    parsed = module._USAGE_NORMALIZER.parse_usage(stream, direct_receipt=True)
    case.assertFalse(parsed.has_calibration_attestation)
    case.assertEqual(parsed.to_calibration_usage()["billableTokens"], 12)
    partial = module._USAGE_NORMALIZER.parse_usage(json.dumps(last))
    case.assertNotIn("billableTokens", partial.to_calibration_usage())
    if module.HOST != "qwen-code":
        receipt = run(json.dumps({"type": "result", "usage": {}, "usageMetadata": {"promptTokenCount": 0}}))
        case.assertEqual(receipt["usage"]["inputTokens"], 0)
        mixed = {
            "type": "result",
            "usage": {"input_tokens": 12, "contextBytes": 64},
            "usageMetadata": {"candidatesTokenCount": 4},
        }
        calibrated = module._USAGE_NORMALIZER.parse_usage(json.dumps(mixed))
        case.assertTrue(calibrated.has_calibration_attestation)
        case.assertEqual(calibrated.to_calibration_usage()["outputTokens"], 4)
        case.assertEqual(calibrated.to_calibration_usage()["billableTokens"], 16)
        del mixed["usage"]["input_tokens"]
        case.assertFalse(module._USAGE_NORMALIZER.parse_usage(json.dumps(mixed)).has_calibration_attestation)
    split = '{"type":"message","usage":{"contextBytes":64}}' + chr(10) + '{"type":"result","usage":{"input_tokens":12}}'
    for direct in (False, True):
        case.assertFalse(module._USAGE_NORMALIZER.parse_usage(split, direct_receipt=direct).has_calibration_attestation)
    full = '{"type":"result","usage":{"contextBytes":64,"input_tokens":12,"output_tokens":4}}'
    calibration = module._USAGE_NORMALIZER.parse_usage(full)
    case.assertTrue(calibration.has_calibration_attestation)
    case.assertEqual(calibration.to_calibration_usage()["billableTokens"], 16)
    for kind in (" ", "", None, " result", "error ", "a\tb"):
        with case.subTest(kind=kind), case.assertRaises(LifecycleError):
            run(
                json.dumps({"type": kind, "failed": True, "status": "failed", "error": "fatal"})
                + chr(10)
                + '{"type":"result"}'
            )
    for stream in (
        chr(12) + chr(10) + '{"type":"result"}',
        '{"status":"failed","failed":true,"error":"fatal"}' + chr(10) + '{"type":"result"}',
        '{"type":"result","usage":{"input_tokens":NaN}}',
        '{"type":"result","usage":{"input_tokens":Infinity}}',
        '{"type":"result","failed":true,"failed":false}',
        '{"type":"message","session_id":"A","usage":{"input_tokens":12}}'
        + chr(10)
        + '{"type":"result","session_id":"B","usage":{"output_tokens":4}}',
        '{"type":"result","failed":true}',
        '{"type":"result","is_error":"true"}',
        "",
        "not-json",
        '{"type":"message"}',
        '{"type":"result","status":"failed"}',
        '{"type":"result","error":"failed"}',
        '{"type":"result","status":"running"}',
        '{"type":"result"}' + chr(10) + '{"type":"error"}',
    ):
        with case.subTest(stream=stream), case.assertRaises(LifecycleError):
            run(stream)
    with case.assertRaises(LifecycleError):
        run('{"type":"result"}', 1)


def _load_runner():
    spec = importlib.util.spec_from_file_location("gemini_cli_adapter_runner", RUNNER)
    if spec is None or spec.loader is None:
        raise AssertionError("failed to load gemini-cli runner")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
