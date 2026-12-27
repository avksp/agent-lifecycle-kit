"""Prior controller ownership requires retained identities and exact bytes."""

import contextlib
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.workflow import plan_ownership
from agent_lifecycle.workflow.plan_adoption import _archive_prior_snapshot
from agent_lifecycle.workflow.state import load_state
from tests.workflow.test_plan_ownership import _audit_inputs, _registered_paths


class PriorOwnershipTests(unittest.TestCase):
    def test_archived_inventory_is_independent_and_binds_only_recorded_files(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            root = Path.cwd()
            state, _, _, _, review, *_ = _audit_inputs(self, root, False)
            original = load_state(state)
            expected = _registered_paths(original)
            _archive_prior_snapshot(original)
            prior = original["priorSnapshots"][-1]
            self.assertEqual(prior["manifestPath"], original["manifestPath"])
            self.assertEqual(prior["packetSet"], original["packetSet"])
            self.assertIsNot(prior["packetSet"], original["packetSet"])
            latest = dict(original, planRevision=prior["planRevision"] + 1, planDigest="a" * 64)
            task = original["tasks"][0]
            observed = expected | {review, "work/extra.json"}
            verify = plan_ownership.verified_prior_paths
            self.assertEqual(verify(root, latest, task, observed), expected)
            for change in ({"runId": "other"}, {"packageId": "other"}, {"planRevision": prior["planRevision"]}):
                with self.subTest(change=change):
                    self.assertFalse(verify(root, {**latest, **change}, task, observed))
            self.assertFalse(verify(root, latest, dict(task, id="WS-02"), observed))
            for name in sorted(expected):
                with self.subTest(path=name):
                    path = root / name
                    raw = path.read_bytes()
                    path.write_bytes(raw + b" ")
                    with self.assertRaises(LifecycleError):
                        verify(root, latest, task, observed)
                    path.write_bytes(raw)
            prior.pop("packetSet")
            self.assertFalse(verify(root, latest, task, observed))
