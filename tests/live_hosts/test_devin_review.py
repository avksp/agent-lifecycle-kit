"""Offline one-call Devin export fixtures. No provider or workspace access."""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from tools.live_hosts import devin_review as devin
from tools.live_hosts import review_mesh_runner as runner

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, sha256_hex
from agent_lifecycle.review_mesh import build_review_mesh_assignment_packet, build_review_mesh_profile
from tests.review_mesh.test_result_import import _raw_output


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.route = runner.Route("devin", "fixture-model", "high", True)
        self.model = devin.Model(self.route, "Fixture High", "fixture-high")
        self.profile = build_review_mesh_profile(independence_required=False, live_calls_allowed=True)
        identity = self.route.identities()
        pkt = build_review_mesh_assignment_packet(
            source={"kind": "TASK", "label": "WS-01", "digest": "a" * 64},
            profile=self.profile,
            mode="leader-draft-multi-review",
            phase="plan-review",
            assignment_id="RM-1",
            reviewer_id="rev",
            reviewer_role="plan-reviewer",
            reviewer_host_identity_hash=identity["hostIdentityHash"],
            reviewer_model_identity_hash=identity["modelIdentityHash"],
        )
        self.key = runner.Key(pkt["assignment"]["assignmentDigest"], pkt["packetDigest"], self.route.digest())
        self.wire = canonical_bytes(pkt)
        self.answer = canonical_bytes(dict(_raw_output(), liveCallsStarted=True))
        self.stdout = self.answer + b"\n"
        self.document = dict(
            schema_version="ATIF-v1.7",
            session_id="synthetic-1",
            agent=dict(name="devin", version="3000.18.13", model_name=self.model.label),
            steps=[
                dict(step_id=1, source="user", message=self.wire.decode()),
                dict(step_id=2, source="system", message="local"),
                dict(
                    step_id=3,
                    source="agent",
                    message=self.answer.decode(),
                    model_name=self.model.uid,
                    extra=dict(generation_model=self.model.uid),
                    tool_calls=[],
                    metrics=dict(prompt_tokens=15000, completion_tokens=50, cached_tokens=12000),
                ),
            ],
            final_metrics=dict(
                total_steps=3, total_prompt_tokens=15000, total_completion_tokens=50, total_cached_tokens=12000
            ),
        )
        self.pin = self.receipt()

    def receipt(self):
        return devin.Receipt(
            self.key,
            self.model,
            sha256_hex(b"synthetic-1"),
            sha256_hex(canonical_bytes(self.document)),
            sha256_hex(self.stdout),
            0,
        )

    def observe(self, **overrides):
        args = dict(
            key=self.key,
            model=self.model,
            packet=self.wire,
            receipt=self.pin,
            export=canonical_bytes(self.document),
            stdout=self.stdout,
        )
        return devin.observe(**{**args, **overrides})

    def test_capture_and_replay_through_runner(self):
        case = self

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        calls = []
        capture = root / "export"
        stdout = root / "stdout"
        published = root / "result"

        class Owner:
            def acquire(self, key):
                case.assertEqual(key, case.key)
                if capture.exists():
                    self.observation = case.observe(key=key, export=capture.read_bytes(), stdout=stdout.read_bytes())
                    return runner.Saved(key, self.observation, published.read_bytes() if published.exists() else None)
                return runner.Start(key, self.invoke)

            def invoke(self, wire):
                calls.append(wire)
                capture.write_bytes(canonical_bytes(case.document))
                stdout.write_bytes(case.stdout)
                return case.observe(packet=wire)

            def save(self, key, observation):
                case.assertEqual(key, case.key)
                self.observation = observation

            def publish(self, key, observation, result):
                case.assertEqual(key, case.key)
                case.assertEqual(observation, self.observation)
                with published.open("xb") as stream:
                    stream.write(result)

        def execute(owner):
            return runner.run_assignment(
                owner,
                packet=self.wire,
                profile=canonical_bytes(self.profile),
                approved_digest=self.key.packet,
                route=self.route,
            )

        with (
            patch.object(runner, "import_review_mesh_result", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            execute(Owner())
        self.assertTrue(capture.exists())
        self.assertFalse(published.exists())
        for _ in range(2):
            owner = Owner()
            result = execute(owner)
            self.assertEqual(result["status"], "FAIL")
            self.assertFalse(result["roundParticipation"]["eligible"])
        self.assertEqual(calls, [self.wire])
        self.assertEqual(owner.observation.response, self.answer)
        usage = json.loads(owner.observation.usage)
        self.assertEqual(usage["inputTokens"], 15000)
        self.assertEqual(usage["cachedInputTokens"], 12000)
        self.assertEqual(usage["outputTokens"], 50)
        self.assertNotIn(b"synthetic-1", published.read_bytes())

    def test_owner_pins_and_exact_answer(self):
        for change in (
            dict(exit_code=False),
            dict(exit_code=1),
            dict(session="b" * 64),
            dict(export="c" * 64),
            dict(stdout="d" * 64),
        ):
            with self.subTest(change=change), self.assertRaises(LifecycleError):
                self.observe(receipt=self.pin._replace(**change))
        for key in self.key._fields:
            with self.assertRaises(LifecycleError):
                self.observe(key=self.key._replace(**{key: "0" * 64}))
        self.stdout += b"\n"
        with self.assertRaises(LifecycleError):
            self.observe(receipt=self.receipt())

    def test_observed_steps_and_input_must_match(self):
        original = self.document
        for obj, changes in (
            ("agent", dict(version="unknown", model_name="other")),
            (-1, dict(model_name="other", extra={}, tool_calls=[{}], step_id=True, message="other")),
            (1, dict(source="user", step_id=7)),
            (0, dict(message=self.wire.decode() + " ")),
        ):
            for k, v in changes.items():
                self.document = deepcopy(original)
                target = self.document[obj] if obj == "agent" else self.document["steps"][obj]
                target[k] = v
                with self.subTest(obj=obj, key=k), self.assertRaises(LifecycleError):
                    self.observe(receipt=self.receipt())

    def test_unknown_and_conflict_retain_answer(self):
        for value in (None, 15001, False):
            self.document["final_metrics"]["total_prompt_tokens"] = value
            obs = self.observe(receipt=self.receipt())
            self.assertEqual(obs.response, self.answer)
            self.assertIsNone(json.loads(obs.usage)["inputTokens"])

    def test_rebound_receipt_cannot_change_packet_or_mapping(self):
        for name in self.key._fields:
            key = self.key._replace(**{name: "0" * 64})
            with self.assertRaises(LifecycleError):
                self.observe(key=key, receipt=self.pin._replace(key=key))
        with self.assertRaises(LifecycleError):
            self.observe(model=self.model._replace(uid="another"))
        with self.assertRaises(LifecycleError):
            self.observe(packet=self.wire + b"\n")

    def test_conflicting_cache_and_missing_usage_do_not_discard_output(self):
        self.document["final_metrics"]["total_cached_tokens"] = 16000
        self.document["steps"][-1]["metrics"]["cached_tokens"] = 16000
        usage = json.loads(self.observe(receipt=self.receipt()).usage)
        self.assertEqual(usage["conflicts"], ["cachedInputTokens"])
        self.assertIsNone(usage["cachedInputTokens"])
        del self.document["final_metrics"]
        del self.document["steps"][-1]["metrics"]
        obs = self.observe(receipt=self.receipt())
        self.assertEqual(obs.response, self.answer)
        self.assertIsNone(json.loads(obs.usage)["outputTokens"])

    def test_unknown_step_total_is_not_a_mismatch(self):
        self.document["final_metrics"]["total_steps"] = None
        self.assertEqual(self.observe(receipt=self.receipt()).response, self.answer)
        for invalid in (True, 2, 3.0):
            self.document["final_metrics"]["total_steps"] = invalid
            with self.assertRaises(LifecycleError):
                self.observe(receipt=self.receipt())
