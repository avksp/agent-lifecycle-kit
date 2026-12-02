from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_lifecycle.contracts import LifecycleError  # noqa: E402
from agent_lifecycle.host_protocol import HostOperationReceipt, HostOperationRequest  # noqa: E402
from agent_lifecycle.host_protocol.contracts import require_host_identifier  # noqa: E402

# ARG-02: operationId / capability are consumed by adapters, evidence paths and host commands.
VALID_IDENTIFIERS = ("install", "model-route-execution", "codex-install-fixture", "op_1.2", "a" * 64)
INVALID_IDENTIFIERS = (
    "Install",
    "run tests",
    "a" * 65,
    "-install",
    "_install",
    "install\n",
    "",
    "install;id",
)


class HostOperationIdentifierTests(unittest.TestCase):
    def test_conforming_identifiers_round_trip(self) -> None:
        for identifier in VALID_IDENTIFIERS:
            with self.subTest(identifier=identifier):
                self.assertEqual(require_host_identifier(identifier, "operationId"), identifier)
                request = HostOperationRequest(operation_id=identifier, capability="run-tests")
                receipt = HostOperationReceipt(operation_id=identifier, capability="run-tests", status="PASS")
                self.assertEqual(HostOperationRequest.from_json(request.to_json()).operation_id, identifier)
                self.assertEqual(HostOperationReceipt.from_json(receipt.to_json()).operation_id, identifier)

    def test_request_rejects_non_conforming_operation_id_and_capability(self) -> None:
        for field in ("operationId", "capability"):
            for identifier in INVALID_IDENTIFIERS:
                with self.subTest(field=field, identifier=identifier):
                    payload = HostOperationRequest(operation_id="op-1", capability="run-tests").to_json()
                    payload[field] = identifier
                    with self.assertRaises(LifecycleError) as raised:
                        HostOperationRequest.from_json(payload)
                    self.assertEqual(raised.exception.code, "invalid-host-operation")
                    if identifier:
                        # Present-but-malformed values get the regex guidance; empty ones keep "is required".
                        self.assertEqual(raised.exception.details, {"field": field})
                        self.assertIn("at most 64 characters", raised.exception.message)

    def test_receipt_rejects_non_conforming_operation_id_and_capability(self) -> None:
        for field in ("operationId", "capability"):
            for identifier in INVALID_IDENTIFIERS:
                with self.subTest(field=field, identifier=identifier):
                    payload = HostOperationReceipt(operation_id="op-1", capability="run-tests", status="PASS").to_json()
                    payload[field] = identifier
                    with self.assertRaises(LifecycleError) as raised:
                        HostOperationReceipt.from_json(payload)
                    self.assertEqual(raised.exception.code, "invalid-host-operation")

    def test_rejected_identifier_is_not_echoed_in_error(self) -> None:
        with self.assertRaises(LifecycleError) as raised:
            require_host_identifier("op\nFORGED-LOG-LINE", "operationId")
        self.assertNotIn("FORGED", str(raised.exception))
        self.assertNotIn("FORGED", str(raised.exception.details))


if __name__ == "__main__":
    unittest.main()
