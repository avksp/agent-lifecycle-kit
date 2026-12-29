"""Host integration with a local fake owner. No real transport or budget."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from tools.live_hosts import review_mesh_runner as runner

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.canonical import load_json_object
from agent_lifecycle.review_mesh import build_review_mesh_assignment_packet, build_review_mesh_profile
from tests.review_mesh.test_result_import import _raw_output


class LocalOwner:
    """Disposable single-scope fixture. Claim survives process loss and is never reissued."""

    def __init__(self, path):
        self.path = path
        self.now = 1
        self.expiry = 2
        self.capable = True
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, packet TEXT, response BLOB, usage BLOB, result BLOB)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY)")

    def acquire(self, key):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT packet,response,result FROM attempts WHERE id=?", (key.assignment,)).fetchone()
            if row:
                packet, response, result = row
                if packet != key.packet or response is None:
                    raise LifecycleError("uncertain", "Reconciliation required")
                return runner.Saved(key, response, result)
            if self.now >= self.expiry or not self.capable:
                raise LifecycleError("denied", "Cannot start")
            db.execute("INSERT INTO attempts(id,packet) VALUES(?,?)", key)
            return runner.Start(key, lambda packet: self.invoke(key, packet))

    def invoke(self, key, packet):
        document = load_json_object(packet)
        if (
            document.get("packetDigest") != key.packet
            or canonical_bytes(document) != packet
            or canonical_digest({k: v for k, v in document.items() if k != "packetDigest"}) != key.packet
            or document["assignment"]["assignmentDigest"] != key.assignment
        ):
            raise LifecycleError("denied", "Packet differs")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self.now >= self.expiry or not self.capable:
                raise LifecycleError("denied", "Admission expired")
            change = db.execute(
                "INSERT OR IGNORE INTO calls SELECT id FROM attempts WHERE id=? AND packet=? AND response IS NULL", key
            )
            if change.rowcount != 1:
                raise LifecycleError("denied", "Start unavailable")
        return runner.Observation(canonical_bytes(_raw_output()), b'{"tokens":null}')

    def save(self, key, observation):
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute(
                "UPDATE attempts SET response=?,usage=? WHERE id=? AND packet=? AND response IS NULL",
                (*observation, *key),
            )
            if changed.rowcount != 1:
                raise LifecycleError("conflict", "Response already stored")

    def publish(self, key, response, result):
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute(
                "UPDATE attempts SET result=? WHERE id=? AND packet=? AND response=? AND result IS NULL",
                (result, *key, response),
            )
            if not changed.rowcount and db.execute(
                "SELECT result FROM attempts WHERE id=? AND packet=? AND response=?", (*key, response)
            ).fetchone() != (result,):
                raise LifecycleError("conflict", "Different stored result")


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        self.host = LocalOwner(self.path)
        self.profile = build_review_mesh_profile(independence_required=False)
        self.packet = build_review_mesh_assignment_packet(
            source={"kind": "TASK", "label": "WS-01", "digest": "a" * 64},
            profile=self.profile,
            mode="leader-draft-multi-review",
            phase="plan-review",
            assignment_id="RM-1",
            reviewer_id="rev",
            reviewer_role="plan-reviewer",
        )
        self.pin = self.packet["packetDigest"]

    def execute(self):
        return runner.run_assignment(
            self.host,
            packet=canonical_bytes(self.packet),
            profile=canonical_bytes(self.profile),
            approved_digest=self.pin,
        )

    def counts(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT (SELECT count(*) FROM calls),count(*),count(response),count(usage),count(result) FROM attempts"
            ).fetchone()

    def test_competition(self):
        gate = Barrier(2)

        def run():
            gate.wait(timeout=5)
            try:
                return self.execute()
            except LifecycleError as error:
                self.assertEqual(error.code, "uncertain")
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
        self.host = LocalOwner(self.path)
        self.host.now = self.host.expiry
        self.assertEqual(self.execute(), self.execute())
        self.assertEqual(self.counts(), (1, 1, 1, 1, 1))

    def test_uncertain_after_call(self):
        with patch.object(self.host, "save", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.execute()
        with self.assertRaises(LifecycleError):
            self.execute()
        self.assertEqual(self.counts(), (1, 1, 0, 0, 0))

    def test_refused_before_claim(self):
        for attr in ("expiry", "capable"):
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
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE attempts SET result=?", (b"{}",))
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
        key = runner.Key(self.packet["assignment"]["assignmentDigest"], self.pin)
        invoke = self.host.acquire(key).invoke
        with self.assertRaises(LifecycleError):
            invoke(canonical_bytes({**self.packet, "budgetCap": {}}))
        self.assertEqual(self.counts(), (0, 1, 0, 0, 0))
        invoke(canonical_bytes(self.packet))
        with self.assertRaises(LifecycleError):
            invoke(canonical_bytes(self.packet))
        self.assertEqual(self.counts(), (1, 1, 0, 0, 0))
