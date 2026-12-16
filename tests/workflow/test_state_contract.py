from __future__ import annotations

import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.authority_io import read_authority_bytes
from agent_lifecycle.contracts.canonical import canonical_bytes
from agent_lifecycle.workflow import initialize_workflow_state, status
from agent_lifecycle.workflow.run_transitions import block_run
from tests.contracts.test_operator_signature import state as operator_state


class WorkflowStateContractTests(unittest.TestCase):
    def test_init_rejects_invalid_storage_paths_before_creating_any_files(self) -> None:
        for field, value in (
            ("event_log", "../outside.jsonl"),
            ("event_log", "C:events.jsonl"),
            ("event_log", "C:/events.jsonl"),
            ("event_log", "//server/share/events.jsonl"),
            ("event_log", "\\\\server\\share\\events.jsonl"),
            ("event_log", "events.jsonl:stream"),
            ("package_root", "C:/outside"),
        ):
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_path = root / "not-created" / "run.state.json"
                with self.assertRaises(LifecycleError) as raised:
                    initialize_workflow_state(state_path, run_id="run", package_id="package", **{field: value})
                self.assertEqual(raised.exception.code, "invalid-workflow-state")
                self.assertEqual(list(root.iterdir()), [])

    def test_duplicate_state_member_blocks_transition_before_event_or_state_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "run.state.json"
            initialize_workflow_state(state_path, run_id="run", package_id="package")
            original = state_path.read_bytes()
            ambiguous = original.replace(b'"stateRevision":1', b'"stateRevision":2,"stateRevision":1')
            self.assertNotEqual(ambiguous, original)
            state_path.write_bytes(ambiguous)
            with self.assertRaises(LifecycleError) as raised:
                block_run(
                    state_path,
                    operation_id="must-not-commit",
                    expected_revision=1,
                    blocker_code="test-only",
                    reason="duplicate state must be rejected",
                )
            self.assertEqual(raised.exception.code, "invalid-json")
            self.assertEqual(state_path.read_bytes(), ambiguous)
            self.assertFalse((Path(tmp) / "events.jsonl").exists())

    def test_init_creates_unbound_private_v4_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "run.state.json"
            payload = initialize_workflow_state(state_path, run_id="run", package_id="package")
            self.assertEqual(payload["phase"], "AWAITING_AUTHORIZATION")
            self.assertEqual(set(payload["identity"]), {"path", "sha256", "bytes", "stateRevision"})
            self.assertEqual(status(state_path)["schemaVersion"], "agent-workflow-status.v1")
            with self.assertRaises(FileExistsError):
                initialize_workflow_state(state_path, run_id="run", package_id="package")

    def test_status_uses_validated_v7_bytes_without_an_additional_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "run.state.json"
            state = operator_state()
            canonical = canonical_bytes(state)
            raw = canonical + b"\n"
            path.write_bytes(raw)
            journal = root / state["eventLog"]
            journal.write_bytes(b'{"marker":"retain-existing-bytes"}\n')
            entries = set(root.iterdir())

            with patch(
                "agent_lifecycle.contracts.workflow_state_authority.read_authority_bytes",
                wraps=read_authority_bytes,
            ) as read:
                identity = status(path, full=False)["identity"]
                # The existing root discovery and rooted validation reads suffice.
                self.assertEqual(read.call_count, 2)

            self.assertEqual(identity["sha256"], sha256(canonical).hexdigest())
            self.assertEqual(identity["bytes"], len(raw))
            self.assertEqual(identity["canonicalJson"], {"sha256": identity["sha256"], "bytes": len(canonical)})
            self.assertEqual(identity["file"], {"sha256": sha256(raw).hexdigest(), "bytes": len(raw)})
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(journal.read_bytes(), b'{"marker":"retain-existing-bytes"}\n')
            self.assertEqual(set(root.iterdir()), entries)


if __name__ == "__main__":
    unittest.main()
