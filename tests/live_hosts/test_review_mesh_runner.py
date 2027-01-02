"""Host custody with a synthetic adapter. No real transport or budget."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from tools.live_hosts import review_mesh_runner as runner
from tools.live_hosts.review_mesh_owner import Capture, FileOwner

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.review_mesh import build_review_mesh_assignment_packet, build_review_mesh_profile
from tests.review_mesh.test_result_import import _raw_output

LOCAL = runner.Route("fixture-host", "fixture-model", "high", False)


class LocalOwner(FileOwner):
    """Use synthetic capture bytes with the same custody as the host."""

    def __init__(self, path, key, wire):
        self.now = 1
        self.expiry = 2
        self.capable = True
        self.isolated = True
        self.actual = LOCAL
        self.output = dict(_raw_output(), liveCallsStarted=False)

        def admit():
            return self.now < self.expiry and self.capable and self.isolated and key.route == LOCAL.digest()

        def dispatch(_wire):
            with (path / "call").open("xb") as stream:
                stream.write(b"1")
            return Capture(
                canonical_bytes({"route": self.actual.digest() if self.actual else None, "tokens": None}),
                canonical_bytes(self.output),
            )

        def restore(capture):
            fields = json.loads(capture.pins)
            return runner.Observation(capture.export, canonical_bytes({"tokens": fields["tokens"]}), fields["route"])

        super().__init__(path, key, wire, lambda: True, admit, dispatch, restore)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.route = LOCAL
        self.profile = build_review_mesh_profile(independence_required=False)
        self.packet = build_review_mesh_assignment_packet(
            source={"kind": "TASK", "label": "WS-01", "digest": "a" * 64},
            profile=self.profile,
            mode="leader-draft-multi-review",
            phase="plan-review",
            assignment_id="RM-1",
            reviewer_id="rev",
            reviewer_role="plan-reviewer",
            reviewer_host_identity_hash=LOCAL.identities()["hostIdentityHash"],
            reviewer_model_identity_hash=LOCAL.identities()["modelIdentityHash"],
        )
        self.pin = self.packet["packetDigest"]
        self.key = runner.Key(self.packet["assignment"]["assignmentDigest"], self.pin, self.route.digest())
        self.scope = self.path / self.key.assignment
        self.host = self.open_owner()

    def open_owner(self):
        return LocalOwner(self.path, self.key, canonical_bytes(self.packet))

    def execute(self, owner=None):
        return runner.run_assignment(
            owner or self.host,
            packet=canonical_bytes(self.packet),
            profile=canonical_bytes(self.profile),
            approved_digest=self.pin,
            route=self.route,
        )

    def counts(self):
        return tuple(
            int(path.is_file())
            for path in (
                self.path / "call",
                self.scope / "claim",
                self.scope / "capture/export",
                self.scope / "capture/pins",
                self.scope / "import/result",
            )
        )

    def test_interrupted_capture_publication(self):
        from agent_lifecycle.contracts import authority_io

        original = authority_io._write_fd

        def fault(fd, data, **kwargs):
            if data == canonical_bytes(self.host.output):
                original(fd, data[:8], **kwargs)
                raise OSError("interrupted")
            original(fd, data, **kwargs)

        with patch.object(authority_io, "_write_fd", fault), self.assertRaises(LifecycleError):
            self.execute()
        self.host = self.open_owner()
        with self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (1, 1, 0, 0, 0))

    def test_interrupted_import_reuses_capture(self):
        from agent_lifecycle.contracts import authority_io

        original = authority_io._write_fd

        def fault(fd, data, **kwargs):
            if b'"resultDigest"' in data:
                original(fd, data[:8], **kwargs)
                raise OSError("interrupted")
            original(fd, data, **kwargs)

        with patch.object(authority_io, "_write_fd", fault), self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (1, 1, 1, 1, 0))
        self.assertEqual(self.execute(self.open_owner()), self.execute(self.open_owner()))
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_revoked_access_prevents_recovery(self):
        self.execute()
        self.host.access = lambda: False
        with patch.object(self.host, "restore", side_effect=AssertionError), self.assertRaises(LifecycleError):
            self.execute()

    def test_concurrent_reimport(self):
        with (
            patch.object(runner, "import_review_mesh_result", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.execute()
        barrier = Barrier(2)
        original = FileOwner.publish

        def publish(owner, *args):
            barrier.wait(timeout=5)
            return original(owner, *args)

        with patch.object(FileOwner, "publish", publish), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda owner: self.execute(owner), [self.open_owner(), self.open_owner()]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_competition(self):
        gate = Barrier(2)

        def run():
            gate.wait(timeout=5)
            try:
                return self.execute(self.open_owner())
            except LifecycleError as error:
                self.assertEqual(error.code, "review-start-uncertain")
                return None

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            results = [f.result(timeout=10) for f in futures]
        one = self.execute()
        self.assertIn(one, results)
        self.assertEqual(one["status"], "FAIL")
        self.assertFalse(one["roundParticipation"]["eligible"])
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_reimport_after_failure(self):
        with (
            patch.object(runner, "import_review_mesh_result", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.execute()
        self.assertEqual(self.counts(), (1, 1, 1, 1, 0))
        self.host = self.open_owner()
        self.host.now = self.host.expiry
        self.assertEqual(self.execute(), self.execute())
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_uncertain_after_call(self):
        with self.assertRaises(RuntimeError):

            def fail(wire):
                original(wire)
                raise RuntimeError

            original = self.host.dispatch
            self.host.dispatch = fail
            self.execute()
        with self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (1, 1, 0, 0, 0))

    def test_refused_before_claim(self):
        for attr in ("expiry", "capable", "isolated"):
            with patch.object(self.host, attr, 0), self.assertRaises(LifecycleError):
                self.execute()
        with patch.dict(self.profile, {"profileId": "other"}), self.assertRaises(LifecycleError):
            self.execute()
        self.packet["reviewerTask"]["promptAuthorityGranted"] = True
        with self.assertRaises(LifecycleError):
            self.execute()
        self.pin = self.packet["packetDigest"] = canonical_digest(
            {k: v for k, v in self.packet.items() if k != "packetDigest"}
        )
        with self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_expired_between_acquisition_and_call(self):
        acquire = self.host.acquire

        def expire(key):
            start = acquire(key)
            self.host.now = self.host.expiry
            return start

        with patch.object(self.host, "acquire", side_effect=expire), self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (0, 1, 0, 0, 0))

    def test_conflicting_saved_result_is_not_replaced(self):
        self.execute()
        path = self.scope / "import/result"
        changed = path.read_bytes() + b" "
        path.write_bytes(changed)
        with self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(path.read_bytes(), changed)
        path.write_bytes(b"{}")
        with self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_session_inputs_denied_even_under_an_approved_packet_digest(self):
        from agent_lifecycle.review_mesh.assignments import reviewer_packet_from_assignment

        original = self.packet["assignment"]
        for extra in ({"sessionDigest": "a" * 64}, {"cumulativeUsageRequired": True}, {"cumulativeUsageRequired": 1}):
            assignment = dict(original)
            assignment["subject"] = {**assignment["subject"], **extra}
            assignment["assignmentDigest"] = canonical_digest(
                {k: v for k, v in assignment.items() if k != "assignmentDigest"}
            )
            self.packet = reviewer_packet_from_assignment(assignment, profile=self.profile)
            self.pin = self.packet["packetDigest"]
            with self.subTest(extra=extra), self.assertRaises(LifecycleError):
                self.execute()
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_start_is_bound_and_consumed_once(self):
        key = runner.Key(self.packet["assignment"]["assignmentDigest"], self.pin, self.route.digest())
        invoke = self.host.acquire(key).invoke
        with self.assertRaises(LifecycleError):
            invoke(canonical_bytes({**self.packet, "budgetCap": {}}))
        self.assertEqual(self.counts(), (0, 1, 0, 0, 0))
        invoke(canonical_bytes(self.packet))
        with self.assertRaises(LifecycleError):
            invoke(canonical_bytes(self.packet))
        self.assertEqual(self.counts(), (1, 1, 1, 1, 0))

    def test_unexpected_model_keeps_response_without_import_or_retry(self):
        self.host.actual = self.host.actual._replace(model="other")
        for _ in range(2):
            with self.assertRaisesRegex(LifecycleError, "Observed route"):
                self.execute()
            self.host = self.open_owner()
            self.assertEqual(self.counts(), (1, 1, 1, 1, 0))

    def test_pinned_host_model_and_live_permission_checked_before_acquisition(self):
        for change in (dict(host="other"), dict(model="other"), dict(live=True), dict(effort=""), dict(live=1)):
            self.route = LOCAL._replace(**change)
            with patch.object(self.host, "acquire", side_effect=AssertionError), self.assertRaises(LifecycleError):
                self.execute()
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_replay_requires_observed_route(self):
        self.execute()
        for actual in (None, LOCAL._replace(host="other"), LOCAL._replace(effort="max"), LOCAL._replace(live=True)):
            (self.scope / "capture/pins").write_bytes(
                canonical_bytes(dict(route=actual.digest() if actual else None, tokens=None))
            )
            with self.assertRaisesRegex(LifecycleError, "Observed route"):
                self.execute()
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_different_effort_cannot_get_another_start(self):
        self.execute()
        self.route = LOCAL._replace(effort="max")
        self.assertEqual(self.route.identities(), LOCAL.identities())
        with self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_missing_live_status_keeps_private_observation(self):
        del self.host.output["liveCallsStarted"]
        for _ in range(2):
            with self.assertRaisesRegex(LifecycleError, "live status"):
                self.execute()
        self.assertEqual(self.counts(), (1, 1, 1, 1, 0))

    def test_unmeasured_usage_and_no_concrete_names_in_import(self):
        reports = {}
        result = runner.run_assignment(
            self.host,
            packet=canonical_bytes(self.packet),
            profile=canonical_bytes(self.profile),
            approved_digest=self.pin,
            route=self.route,
            usage_by_attempt=reports,
        )
        report = reports[f"{self.key.assignment}-attempt-1"]
        self.assertFalse(report["replayed"])
        self.assertIsNone(report["usage"]["inputTokens"])
        self.assertEqual(report["warnings"][0]["code"], "cross-check-budget-usage-unavailable")
        self.assertEqual(result, self.execute())
        for name in (LOCAL.host, LOCAL.model):
            self.assertNotIn(name.encode(), canonical_bytes(self.packet))
            self.assertNotIn(name.encode(), canonical_bytes(result))
        self.assertEqual(self.host.acquire(self.key).observation.usage, b'{"tokens":null}')

    def test_private_host_in_approved_reviewer_label_stops_before_claim(self):
        from agent_lifecycle.review_mesh.assignments import reviewer_packet_from_assignment

        assignment = self.packet["assignment"]
        assignment["reviewer"]["id"] = LOCAL.host
        assignment["assignmentDigest"] = canonical_digest(
            {k: v for k, v in assignment.items() if k != "assignmentDigest"}
        )
        self.packet = reviewer_packet_from_assignment(assignment, profile=self.profile)
        self.pin = self.packet["packetDigest"]
        with self.assertRaisesRegex(LifecycleError, "Private route"):
            self.execute()
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))

    def test_private_model_in_finding_remains_local_on_replay(self):
        self.host.output["findings"][0]["message"] = f"Reviewed by {LOCAL.model.upper()}."
        for _ in range(2):
            with self.assertRaisesRegex(LifecycleError, "Private route"):
                self.execute()
            self.host = self.open_owner()
            self.assertEqual(self.counts(), (1, 1, 1, 1, 0))

    def test_private_model_aliases_stay_out_of_packet_and_import(self):
        def run(alias):
            return runner.run_bound_assignment(
                lambda *_: self.host,
                aliases=(alias,),
                packet=canonical_bytes(self.packet),
                profile=canonical_bytes(self.profile),
                approved_digest=self.pin,
                route=self.route,
            )

        with self.assertRaisesRegex(LifecycleError, "Private route"):
            run("WS-01")
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0))
        self.host.output["findings"][0]["message"] = "Reviewed by Fixture High via fixture/model#high."
        for alias in ("Fixture High", "fixture/model#high"):
            with self.assertRaisesRegex(LifecycleError, "Private route"):
                run(alias)
            self.assertEqual(self.counts(), (1, 1, 1, 1, 0))
