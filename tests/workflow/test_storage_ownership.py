"""Only exact objects reachable from the current validated state are controller files."""

import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts import workflow_storage as storage
from tests.workflow.test_state_storage import state_fixture


class StorageOwnershipTests(unittest.TestCase):
    def test_inventory_excludes_old_objects_and_rechecks_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            prefix = "work/storage"
            old = storage.prepare_storage(state_fixture(), storage_root=prefix)
            storage.persist_storage(root, old)
            state = state_fixture()
            state["priorSnapshots"] = []
            current = storage.prepare_storage(state, storage_root=prefix)
            storage.persist_storage(root, current)
            expected = {f"{prefix}/{name}" for name in current.objects}
            self.assertTrue(expected)
            self.assertTrue(old.objects.keys() - current.objects.keys())
            self.assertEqual(storage.verified_storage_paths(root, current.state), expected)
            self.assertFalse(storage.verified_storage_paths(root, {"schemaVersion": "agent-workflow-state.v4"}))
            path = root / sorted(expected)[0]
            raw = path.read_bytes()
            path.write_bytes(raw + b" ")
            with self.assertRaises(LifecycleError):
                storage.verified_storage_paths(root, current.state)
