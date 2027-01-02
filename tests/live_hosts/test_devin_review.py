"""Offline one-call Devin and OpenCode export fixtures. No provider or workspace access."""

import json
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

from tools.live_hosts import opencode_review
from tools.live_hosts import review_mesh_capture as capture_host
from tools.live_hosts import review_mesh_runner as runner
from tools.live_hosts.review_mesh_hosts import ReviewCommand
from tools.live_hosts.review_mesh_owner import Capture, FileOwner

from agent_lifecycle.accounting.journal import Journal
from agent_lifecycle.adapter_sessions.external_jobs import external_job_attempt_path, run_external_job
from agent_lifecycle.adapter_sessions.process import run_process
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest, sha256_hex
from agent_lifecycle.contracts.external_job_schemas import build_external_job_request
from agent_lifecycle.contracts.process_execution_schemas import build_process_execution_receipt, command_identity_hash
from agent_lifecycle.review_mesh import build_review_mesh_assignment_packet, build_review_mesh_profile
from tests.accounting.test_journal import PROOF, open_scope
from tests.adapter_sessions.test_process_admission import preparation_operation, qualified_context
from tests.review_mesh.test_result_import import _raw_output


class CaptureTests(unittest.TestCase):
    def setUp(self, host="devin"):
        self.sources = {"source.txt": sha256_hex(b"synthetic")}
        self.route = runner.Route(host, "fixture-model", "high", True)
        self.model = capture_host.Model(self.route, "Fixture High", "fixture-high")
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
        self.native = build_process_execution_receipt(
            status="PASS",
            operation_id=self.key.assignment,
            attempt_id="attempt-review",
            adapter_id=self.route.host,
            command_identity_hash="1" * 64,
            process_identity_hash="2" * 64,
            group_identity_hash=canonical_digest(dict(mode="posix-session", processIdentityHash="2" * 64)),
            elapsed_ms=10,
            cpu_ms={},
            peak_memory_mb={},
            process_count={},
            cleanup=dict(
                status="PASS",
                attestation="ATTESTED",
                mode="posix-session",
                directChildExited=True,
                knownDescendantsGone=True,
            ),
            exit_code=0,
            timed_out=False,
            cancelled=False,
        )
        self.pin = self.receipt()

    def receipt(self):
        return capture_host.Receipt(
            self.key,
            self.model,
            sha256_hex(b"synthetic-1"),
            sha256_hex(canonical_bytes(self.document)),
            sha256_hex(self.stdout),
            "attempt-review",
            "1" * 64,
            "2" * 64,
            self.native["receiptDigest"],
        )

    def observe(self, **overrides):
        args = dict(
            key=self.key,
            model=self.model,
            packet=self.wire,
            receipt=self.pin,
            process=canonical_bytes(self.native),
            export=canonical_bytes(self.document),
            stdout=self.stdout,
        )
        return capture_host.observe(**{**args, **overrides})

    def job_request(self, *, timeout=False):
        return build_external_job_request(
            job_id=self.key.assignment,
            operation=self.key.assignment,
            attempt=1,
            adapter_id=self.route.host,
            execution_kind="PROCESS",
            descriptor_digest="1" * 64,
            plan_digest="2" * 64,
            plan_lock_digest="3" * 64,
            source_revision="synthetic",
            source_snapshot_digest=canonical_digest(self.sources),
            limits=dict(
                maxWallSeconds=1 if timeout else 10,
                maxAttempts=1,
                maxOutputBytes=1048576,
                maxArtifactBytes=4096,
                maxArtifacts=1,
                maxCostMicros=1000,
                maxReportedTokens=20000,
                cancelGraceSeconds=1,
            ),
        )

    def approved(self, root, request, argv, **evidence):
        (root / "source.txt").write_bytes(b"synthetic")
        journal = self.enterContext(Journal(root / "usage.db", PROOF))
        open_scope(journal)
        qualification = dict(
            requestDigest=request["requestDigest"],
            repositoryRootDigest=canonical_digest(str(root.resolve())),
            inputTransport="STDIN",
            qualified=True,
            sourceSnapshotDigest=canonical_digest(self.sources),
            packetDigest=sha256_hex(self.wire),
            renderedInputDigest=sha256_hex(self.wire),
            renderedInputBytes=len(self.wire),
            inputComplete=True,
            providerReady=True,
            readOnlyEnforced=True,
            restrictionBasis="ISOLATED_WORKSPACE",
            allowedArgvDigest=canonical_digest(argv.arguments(self.route) if isinstance(argv, ReviewCommand) else argv),
            observedVersion="3000.18.13",
            modelSelector=self.model.uid,
            modelAvailable=True,
            exactStdinVerified=True,
            routeDigest=self.key.route,
            packetOnlyEnforced=True,
            profileDigest=canonical_digest(self.profile),
        )
        qualification.update(evidence)
        op = replace(
            preparation_operation(),
            input_digest=request["requestDigest"],
            route_qualification=replace(PROOF, digest=canonical_digest(qualification)),
        )

        def qualify(prefix):
            return dict(
                qualified_context(prefix),
                inputDigest=op.input_digest,
                routeQualificationDigest=op.route_qualification.digest,
            )

        admission = JournalPreparationAdmission(journal, op, qualify, clock=lambda: getattr(self, "now", 100))
        return dict(
            key=self.key,
            packet=self.wire,
            profile=canonical_bytes(self.profile),
            route=self.route,
            request=canonical_bytes(request),
            source_pins=self.sources,
            argv=argv,
            repository_root=root,
            job_root=root / "jobs",
            qualification=lambda: dict(qualification),
            preparation=admission,
        )

    def test_devin_command_requires_fresh_evidence(self):
        for changes in (
            dict(observedVersion="3000.18.12"),
            dict(modelSelector="other"),
            dict(modelAvailable=False),
            dict(exactStdinVerified=False),
            dict(raw=True),
            {},
        ):
            with self.subTest(changes=changes):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                command = ReviewCommand(root / "devin", "3000.18.13", self.model.uid)
                expected = command.arguments(self.route)
                self.assertEqual(
                    expected,
                    [
                        str(root / "devin"),
                        "-p",
                        "--process-model",
                        "in-process",
                        "--sandbox",
                        "--permission-mode",
                        "normal",
                        "--respect-workspace-trust",
                        "true",
                        "--verbosity",
                        "1",
                        "--model",
                        self.model.uid,
                        "--export",
                        "review.atif.json",
                    ],
                )
                args = self.approved(root, self.job_request(), expected if changes.get("raw") else command, **changes)
                launch = Mock(side_effect=RuntimeError("isolated boundary"))
                if changes:
                    with self.assertRaises(LifecycleError):
                        runner.run_review_job(**args, isolated_runner=launch)
                    launch.assert_not_called()
                    self.assertEqual(args["preparation"].journal.snapshot("run").active_reservations, 0)
                else:
                    with self.assertRaisesRegex(RuntimeError, "isolated boundary"):
                        runner.run_review_job(**args, isolated_runner=launch)
                    self.assertEqual(launch.call_args.args, (expected,))
                    self.assertEqual(launch.call_args.kwargs["stdin_text"].encode(), self.wire)

    def opencode_case(self):
        self.setUp("opencode")
        self.model = capture_host.Model(self.route, "Fixture High", "fixture/model#high")
        model = dict(providerID="fixture", id="model", variant="high")
        tokens = dict(input=70, output=40, reasoning=0, cache=dict(read=30, write=0))
        agent = "alk-reviewer"
        session = "ses_synthetic1"
        self.document = dict(
            info=dict(id=session, agent=agent, title="alk-review", outcome="succeeded", model=model, tokens=tokens),
            messages=[
                dict(type="user", id="u", text=self.wire.decode(), files=[]),
                dict(
                    type="assistant",
                    id="msg_1",
                    agent=agent,
                    model=model,
                    content=[dict(type="text", text=self.answer.decode())],
                    finish="stop",
                    rawFinish="stop",
                    tokens=tokens,
                ),
                dict(type="idle", id="i", outcome="succeeded"),
            ],
        )
        self.events = [
            dict(
                type=kind,
                sessionID=session,
                part=dict(type=kind.replace("_", "-"), id=f"prt_{i}", sessionID=session, messageID="msg_1"),
            )
            for i, kind in enumerate(("step_start", "text", "step_finish"))
        ]
        self.events[1]["part"]["text"] = self.answer.decode()
        self.events[2]["part"].update(reason="stop", tokens=deepcopy(tokens))
        self.repin_opencode()

    def repin_opencode(self):
        self.stdout = b"".join(canonical_bytes(e) + b"\n" for e in self.events)
        self.pin = self.receipt()._replace(session=sha256_hex(b"ses_synthetic1"))

    def test_opencode_internal_retry_cannot_be_imported_as_one_review(self):
        self.opencode_case()
        retry = dict(type="retry", sessionID="ses_synthetic1", messageID="msg_1", attempt=2, error={"status": 429})
        for event, expected in (
            (retry, {"reasonCode": "OPENCODE_RETRY_OBSERVED"}),
            (dict(retry, sessionID="ses_other"), {}),
            (dict(retry, messageID="msg_other"), {}),
            (dict(retry, type="other"), {}),
        ):
            with self.subTest(event=event):
                self.events.insert(1, event)
                self.repin_opencode()
                self.events.pop(1)
                with self.assertRaises(LifecycleError) as caught:
                    self.observe()
                self.assertEqual(caught.exception.code, "usage-event-limit-exceeded")
                self.assertEqual(caught.exception.details, expected)

        self.events[0]["part"]["messageID"] = "msg_other"
        self.events.insert(1, retry)
        self.repin_opencode()
        with self.assertRaises(LifecycleError) as caught:
            self.observe()
        self.assertEqual(caught.exception.details, {})

    def test_opencode_error_requires_bound_failure_and_exact_event(self):
        argv = [sys.executable, "-I", "-S", "-c", "raise SystemExit(1)"]
        digest = command_identity_hash(argv)
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        process = run_process(
            argv, env=env, timeout_seconds=10, operation_id="job", adapter_id="opencode", attempt_id="job-attempt-1"
        )
        event = dict(
            type="error", timestamp=2, sessionID="ses_fixture", error=dict(type="provider.no-route", message="private")
        )
        start = dict(
            type="step_start",
            timestamp=1,
            sessionID="ses_fixture",
            part=dict(type="step-start", sessionID="ses_fixture", id="prt_test", messageID="msg_test"),
        )
        auth = dict(
            event, error=dict(type="provider.auth", message="private", status=401, response=dict(body="private"))
        )

        def line(record):
            return canonical_bytes(record).decode() + "\n"

        def sample(text):
            return dict(process, stdout=text, outputBytes=len(text.encode()))

        classify = opencode_review.classify_failure
        result = sample(line(event))
        self.assertEqual(classify(result, digest, "job")["reviewFailure"], "ADAPTER_SETUP_FAILED")
        self.assertNotIn("reviewFailure", result)
        self.assertIs(classify(result, digest, "other"), result)
        self.assertIs(classify(result, "0" * 64, "job"), result)
        for change in (
            dict(timedOut=True),
            dict(cancelled=True),
            dict(processStarted=False),
            dict(reviewFailure=None),
            dict(reviewFailure="PROVIDER_REFUSED"),
            dict(outputLimitExceeded=True),
            dict(processReceipt={}),
            dict(processReceipt=dict(process["processReceipt"], resources=None)),
            dict(status="PASS", exitCode=0),
            dict(outputBytes=0),
        ):
            changed = dict(result, **change)
            self.assertIs(classify(changed, digest, "job"), changed)
        pair = line(start) + line(auth)
        self.assertEqual(classify(sample(pair), digest, "job")["reviewFailure"], "PROVIDER_REFUSED")
        quota = dict(auth["error"], type="provider.free-limit", status=429)

        def refusal(error):
            return sample(line(start) + line(dict(event, error=error)))

        for delay in (0, 3000):
            result = refusal(dict(quota, retryAfterMs=delay))
            self.assertEqual(classify(result, digest, "job")["reviewFailure"], "PROVIDER_REFUSED")
        for error in (
            quota,
            dict(auth["error"], retryAfterMs=0),
            dict(quota, status=403, retryAfterMs=0),
            dict(quota, status=429.0, retryAfterMs=0),
            dict(quota, extra=True, retryAfterMs=0),
            *(dict(quota, retryAfterMs=v) for v in (-1, 1.5, "0", False, None)),
        ):
            changed = refusal(error)
            self.assertIs(classify(changed, digest, "job"), changed)
        for text in (
            line(auth),
            pair.rstrip(),
            "\n" + pair,
            pair + line(event),
            "provider.auth\n",
            line(dict(event, error=dict(type="unknown", message="provider.auth"))),
            line(dict(event, type="text")),
            line(dict(event, extra=True)),
            line(start) + line(dict(auth, sessionID="ses_other")),
            pair.replace("401", "401.0"),
            pair.replace("401", "503"),
            pair.replace("private", "x" * 65536),
            pair.replace('"status":401', '"status":403,"status":401'),
        ):
            changed = sample(text)
            self.assertIs(classify(changed, digest, "job"), changed)

    def test_opencode_structured_refusal_before_result_storage(self):
        self._check_refusal(type="provider.auth", status=403)

    def test_opencode_free_limit_before_result_storage(self):
        self._check_refusal(type="provider.free-limit", status=429, retryAfterMs=3000)

    def _check_refusal(self, **details):
        from agent_lifecycle.adapter_sessions.external_jobs import load_external_job_attempt

        self.opencode_case()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = self.job_request()
        command = ReviewCommand(root / "opencode", "2.7.0", self.model.uid)
        start = dict(
            type="step_start",
            timestamp=1,
            sessionID="ses_fixture",
            part=dict(type="step-start", sessionID="ses_fixture", id="prt_test", messageID="msg_test"),
        )
        error = dict(
            type="error",
            timestamp=2,
            sessionID="ses_fixture",
            error=dict(message="fixture-private", response={"body": "fixture-private"}, **details),
        )
        self.stdout = b"".join(canonical_bytes(event) + b"\n" for event in (start, error))
        stub = self.stub_command(False)
        stub[-1] += ";sys.exit(1)"
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        with patch.object(ReviewCommand, "arguments", return_value=stub):
            launch = self.approved(
                root,
                request,
                command,
                observedVersion=command.version,
                effectiveAgent="alk-reviewer",
                freshSessionStore=True,
            )
            view, _ = runner.run_review_job(**launch, isolated_runner=partial(run_process, env=env))
        self.assertEqual(view, load_external_job_attempt(request, job_root=root / "jobs"))
        self.assertIn({"code": "adapter-provider-refused"}, view["result"]["blockers"])
        self.assertNotIn(b"fixture-private", canonical_bytes(view["result"]))
        self.assertEqual(view["result"]["verdict"], "NO_FINAL_VERDICT")
        self.assertIsNone(view["result"]["usage"]["reportedTokens"])
        self.assertFalse(view["result"]["blockingEligible"])

    def test_opencode_replay(self):
        self.opencode_case()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = self.job_request()
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        command = ReviewCommand(root / "opencode", "2.7.0", self.model.uid)
        stub_args = self.stub_command(False)
        row = dict(id="ses_synthetic1", title="alk-review", directory=str(scratch))
        reader = Mock(side_effect=[b"[]", canonical_bytes([row]), canonical_bytes(self.document)])
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        with patch.object(ReviewCommand, "arguments", return_value=stub_args):
            launch = self.approved(
                root,
                request,
                command,
                observedVersion=command.version,
                effectiveAgent="alk-reviewer",
                freshSessionStore=True,
            )
            self.admission = launch["preparation"]
            raw = capture_host.capture_job(
                **launch,
                isolated_runner=partial(run_process, env=env),
                model=self.model,
                scratch=scratch,
                read_session=reader,
            )
        listing = [str(command.binary), "session", "list", "--standalone", "--format", "json", "--max-count", "2"]
        export = [str(command.binary), "session", "export", "--standalone", row["id"]]
        self.assertEqual(
            [c.args for c in reader.call_args_list], [(listing, scratch), (listing, scratch), (export, scratch)]
        )
        self.admission.journal.close()
        self.admission = replace(
            self.admission,
            journal=self.enterContext(Journal(root / "usage.db", PROOF)),
            qualify=Mock(side_effect=AssertionError("requalification")),
        )
        with (
            patch.object(runner, "run_external_job", side_effect=AssertionError("second call")),
            patch.object(ReviewCommand, "arguments", return_value=stub_args),
        ):
            args = dict(
                key=self.key,
                model=self.model,
                packet=self.wire,
                job_root=root / "jobs",
                request=canonical_bytes(request),
                preparation=self.admission,
            )
            for invalid in (None, command._replace(selector="fixture/other#high")):
                with self.assertRaises(LifecycleError):
                    capture_host.restore_capture(raw, command=invalid, **args)
            result = capture_host.restore_capture(raw, command=command, **args)
        with self.assertRaises(LifecycleError):
            capture_host.restore_capture(raw, command=command, **args)
        self.assertEqual(result.response, self.answer)
        self.assertEqual(result.observed_route, self.route.digest())
        usage = json.loads(result.usage)
        self.assertEqual((usage["inputTokens"], usage["cachedInputTokens"], usage["outputTokens"]), (100, 30, 40))

    def test_opencode_requires_fresh_private_store(self):
        self.opencode_case()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        command = ReviewCommand(root / "opencode", "2.7.0", self.model.uid)
        args = self.approved(
            root, self.job_request(), command, observedVersion=command.version, effectiveAgent="alk-reviewer"
        )
        launch, reader = Mock(), Mock()
        for overrides in ({}, {"read_session": reader}, {"read_session": reader, "session_hash": self.pin.session}):
            with self.assertRaises(LifecycleError):
                capture_host.capture_job(**args, isolated_runner=launch, model=self.model, scratch=scratch, **overrides)
        launch.assert_not_called()
        reader.assert_not_called()

    def test_invalid_opencode_session_source_does_not_consume_assignment(self):
        from tools.live_hosts.review_mesh_host import HostRunner, Launch

        self.opencode_case()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        private = root / "owner"
        private.mkdir(mode=0o700)
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = self.job_request()
        command = ReviewCommand(root / "opencode", "2.7.0", self.model.uid)
        stub_args = self.stub_command(False)
        row = dict(id="ses_synthetic1", title="alk-review", directory=str(scratch))
        reader = Mock(side_effect=[b"[]", canonical_bytes([row]), canonical_bytes(self.document)])
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        self.enterContext(patch.object(ReviewCommand, "arguments", return_value=stub_args))
        args = self.approved(
            root,
            request,
            command,
            observedVersion=command.version,
            effectiveAgent="alk-reviewer",
            freshSessionStore=True,
        )
        host = HostRunner(
            root=private,
            access=lambda: True,
            approved_digest=self.key.packet,
            model=self.model,
            command=command,
            request=args["request"],
            job_root=args["job_root"],
            preparation=args["preparation"],
        )
        calls = []

        def isolated(*pos, **kwargs):
            calls.append(pos[0])
            return run_process(*pos, env=env, **kwargs)

        invalid = Launch(
            repository_root=root,
            scratch=scratch,
            source_pins=self.sources,
            admit=lambda: True,
            qualification=args["qualification"],
            isolated_runner=isolated,
        )
        files = dict(packet=args["packet"], profile=args["profile"])
        valid = replace(invalid, read_session=reader)
        for bad in (
            invalid,
            replace(valid, qualification=lambda: dict(valid.qualification(), freshSessionStore=False)),
        ):
            with self.assertRaises(LifecycleError):
                host.run(**files, launch=bad)
            self.assertFalse(list(private.iterdir()))
            reader.assert_not_called()
            self.assertFalse(calls)
        result = host.run(**files, launch=valid)
        self.assertEqual(host.run(**files), result)
        self.assertEqual(calls, [stub_args])
        self.assertEqual(reader.call_count, 3)

    def test_opencode_rechecks_after_listing(self):
        self.opencode_case()
        for mode in ("grant", "source", "occupied"):
            with self.subTest(mode=mode):
                self.now = 100
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
                command = ReviewCommand(root / "opencode", "2.7.0", self.model.uid)
                args = self.approved(
                    root,
                    self.job_request(),
                    command,
                    observedVersion=command.version,
                    effectiveAgent="alk-reviewer",
                    freshSessionStore=True,
                )

                def listing(_argv, _cwd, mode=mode, root=root):
                    if mode == "grant":
                        self.now = 1001
                    if mode == "source":
                        (root / "source.txt").write_bytes(b"changed")
                    return b"[{}]" if mode == "occupied" else b"[]"

                reader = Mock(side_effect=listing)
                launch = Mock(side_effect=AssertionError("unexpected launch"))
                with self.assertRaises(LifecycleError):
                    capture_host.capture_job(
                        **args, isolated_runner=launch, model=self.model, scratch=scratch, read_session=reader
                    )
                reader.assert_called_once()
                launch.assert_not_called()

    def devin_row(self, scratch):
        return dict(
            id="synthetic-1",
            short_id="synthetic-1",
            working_directory=str(scratch),
            working_directory_display="empty",
            last_activity_at=123,
            last_activity_ago="now",
            title="sample",
            state=None,
        )

    def test_devin_listing_requires_exactly_one_new_local_session(self):
        scratch = Path.cwd()
        binary = scratch / "devin"
        row = self.devin_row(scratch)
        listing = [str(binary), "list", "--format", "json", "--process-model", "in-process"]
        reader = Mock(side_effect=[b"[]", canonical_bytes([row])])
        capture_host.devin_session(reader, binary, scratch, before=True)
        self.assertEqual(capture_host.devin_session(reader, binary, scratch, before=False), row["id"])
        self.assertEqual([call.args for call in reader.call_args_list], [(listing, scratch)] * 2)
        for invalid in (
            [],
            [row, row],
            [dict(row, working_directory="other")],
            [dict(row, short_id="wrong")],
            [dict(row, state="running")],
            [dict(row, extra=True)],
            [dict(row, id="../bad", short_id="../bad")],
            [None],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(LifecycleError):
                capture_host.devin_session(Mock(return_value=canonical_bytes(invalid)), binary, scratch, before=False)
        for raw in (canonical_bytes([row]), b"{}", b'[],"more":[]', b" " * 65536 + b"[]"):
            with self.assertRaises(LifecycleError):
                capture_host.devin_session(Mock(return_value=raw), binary, scratch, before=True)

    def test_opencode_ambiguous_session_never_exported(self):
        scratch = Path.cwd()
        binary = scratch / "opencode"
        row = dict(id="ses_1", title="alk-review", directory=str(scratch))
        with self.assertRaises(LifecycleError):
            opencode_review.listed_session(Mock(return_value=canonical_bytes([row])), binary, scratch, before=True)
        for rows in (
            [],
            [row, row],
            [dict(row, id="--help")],
            [dict(row, directory="other")],
            [dict(row, title="other")],
        ):
            reader = Mock(return_value=canonical_bytes(rows))
            with self.assertRaises(LifecycleError):
                opencode_review.read_export(reader, binary, scratch)
            reader.assert_called_once()

    def test_opencode_inconsistent_capture(self):
        self.opencode_case()
        user, answer, end = self.document["messages"]
        for record, field, value in (
            (user, "text", user["text"] + " "),
            (user, "files", ["extra"]),
            (answer, "agent", "other"),
            (answer, "error", "failed"),
            (answer, "id", user["id"]),
            (answer, "content", answer["content"] + [dict(type="tool")]),
            (answer["model"], "variant", "low"),
            (answer["model"], "providerID", "other"),
            (end, "outcome", "cancelled"),
            (self.events[0], "sessionID", "other"),
            (self.events[2]["part"], "messageID", "other"),
            (self.events[2]["part"], "reason", "length"),
            (self.events[1]["part"], "text", "other"),
            (self.events[1]["part"], "type", "tool"),
        ):
            with self.subTest(field=field), patch.dict(record, {field: value}):
                self.repin_opencode()
                with self.assertRaises(LifecycleError):
                    self.observe()
        self.events.append(self.events[-1])
        self.repin_opencode()
        with self.assertRaises(LifecycleError):
            self.observe()

    def test_opencode_unknown_counts_keep_answer(self):
        self.opencode_case()
        self.events[-1]["part"]["tokens"]["input"] = False
        self.document["info"].pop("tokens")
        self.repin_opencode()
        result = self.observe()
        self.assertEqual(result.response, self.answer)
        self.assertIsNone(json.loads(result.usage)["inputTokens"])

    def test_opencode_command_rejects_wrong_mode_and_missing_agent(self):
        route = runner.Route("opencode", "fixture", "high", True)
        path = Path(sys.executable).parent / "opencode"
        command = ReviewCommand(path, "2.7.0", "fixture/model#high")
        self.assertEqual(
            command.arguments(route),
            [
                str(path),
                "run",
                "--standalone",
                "--archived",
                "--title",
                "alk-review",
                "--agent",
                "alk-reviewer",
                "--format",
                "json",
                "--model",
                command.selector,
            ],
        )
        for other in (
            command._replace(version="2.7.1"),
            command._replace(selector="--auto"),
            command._replace(selector="fixture/model#max"),
            command._replace(binary=Path("opencode")),
        ):
            with self.assertRaises(LifecycleError):
                other.arguments(route)
        evidence = dict(
            observedVersion=command.version,
            modelSelector=command.selector,
            modelAvailable=True,
            exactStdinVerified=True,
        )
        with self.assertRaises(LifecycleError):
            command.check(route, evidence)
        command.check(route, dict(evidence, effectiveAgent="alk-reviewer"))

    def test_no_dispatch_on_drift_or_revocation(self):
        for mode in (
            "wire",
            "route",
            "isolation",
            "source",
            "grant",
            "profile",
            "missing",
            "binding",
            "input",
            "argv",
            "key",
        ):
            with self.subTest(mode=mode):
                self.check_refusal(mode)

    def check_refusal(self, mode):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 100
        args = self.approved(root, self.job_request(), ReviewCommand(root / "devin", "3000.18.13", self.model.uid))
        admission = args["preparation"]
        observe = args["qualification"]
        calls = []

        def refresh():
            calls.append(1)
            result = observe()
            if len(calls) == 2:
                if mode == "source":
                    (root / "source.txt").write_bytes(b"changed")
                elif mode == "grant":
                    self.now = 1001
                elif mode == "route":
                    result["routeDigest"] = "0" * 64
                elif mode == "isolation":
                    result["packetOnlyEnforced"] = False
            return result

        args["qualification"] = refresh
        if mode == "wire":
            args["packet"] += b" "
        if mode == "missing":
            args["preparation"] = None
        if mode == "profile":
            args["profile"] = canonical_bytes(dict(self.profile, liveCallsAllowed=False))
        if mode == "key":
            args["key"] = self.key._replace(route="0" * 64)
        if mode == "argv":
            args["argv"] = args["argv"]._replace(binary=root / "other" / "devin")
        if mode == "input":
            args["request"] = canonical_bytes(self.job_request(timeout=True))
        if mode == "binding":
            args["qualification"] = lambda: dict(observe(), restrictionBasis="HOST_RESTRICTIONS")
        launch = Mock(side_effect=AssertionError("unexpected start"))
        with self.assertRaises(LifecycleError):
            runner.run_review_job(**args, isolated_runner=launch)
        launch.assert_not_called()
        late = mode in ("source", "grant", "route", "isolation")
        self.assertEqual(admission.journal.snapshot("run").active_reservations, 100 if late else 0)
        if late:
            self.assertEqual(len(calls), 2)
            with self.assertRaises(LifecycleError):
                runner.run_review_job(**args, isolated_runner=launch)
            launch.assert_not_called()
            self.assertEqual(admission.journal.snapshot("run").active_reservations, 100)

    def stub_command(self, timeout):
        # Offline synthetic transport only. No provider or live admission.
        script = (
            "import sys,time,hashlib; "
            f"assert hashlib.sha256(sys.stdin.buffer.read()).hexdigest()=={sha256_hex(self.wire)!r}; "
            f"sys.stdout.buffer.write({self.stdout!r}); sys.stdout.buffer.flush()"
        )
        argv = [sys.executable, "-I", "-S", "-c", script + ("; time.sleep(30)" if timeout else "")]
        return argv

    def run_stub(self, root, request, *, timeout=False, verdict="PASS"):
        argv = self.stub_command(timeout)
        command = command_identity_hash(argv)
        starts = []

        def launch(*args, **kwargs):
            return run_process(*args, **kwargs, strict_utf8=True, on_started=starts.append, on_input=lambda _: None)

        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        # Keep the real journal, transport and native process receipt. Only
        # replace the CLI template with an offline, cross-platform Python stub.
        command_spec = ReviewCommand(root / "devin", "3000.18.13", self.model.uid)
        with patch.object(ReviewCommand, "arguments", return_value=argv):
            args = self.approved(root, request, command_spec)
        self.admission = args["preparation"]
        with tempfile.TemporaryDirectory() as scratch:

            def isolated(*pos, **kwargs):
                self.assertNotIn("cwd", kwargs)
                self.assertNotIn("env", kwargs)
                return launch(*pos, **kwargs, cwd=Path(scratch), env=env)

            # Exercise native negative transport outcomes under the same admission.
            with (
                patch.object(ReviewCommand, "arguments", return_value=argv),
                patch.object(runner, "run_external_job", partial(run_external_job, verdict=verdict)),
            ):
                view, self.dispatch = runner.run_review_job(**args, isolated_runner=isolated)
        self.assertEqual(self.dispatch.view_digest, view["viewDigest"])
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["commandIdentityHash"], command)
        native = view["processReceipt"]
        self.assertIs(native["timedOut"], timeout)
        pin = self.pin._replace(
            attempt_id=self.key.assignment + "-attempt-1",
            command_hash=command,
            process_hash=starts[0]["processIdentityHash"],
            process_receipt=native["receiptDigest"],
        )
        return pin, view

    def test_successful_process_for_other_command_is_not_bound(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = self.job_request()
        args = self.approved(root, request, ReviewCommand(root / "devin", "3000.18.13", self.model.uid))

        def other(_argv, **kwargs):
            return run_process(
                [sys.executable, "-I", "-S", "-c", "import sys;sys.stdin.read();print('synthetic')"],
                env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
                cwd=root,
                **kwargs,
            )

        with self.assertRaises(LifecycleError) as failure:
            runner.run_review_job(**args, isolated_runner=other)
        self.assertEqual(failure.exception.code, "review-host-command-mismatch")
        args["preparation"].require_recorded_dispatch()

    def test_native_timeout_stops_before_import(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = self.job_request(timeout=True)
        pin, view = self.run_stub(root, request, timeout=True)
        with self.assertRaises(LifecycleError):
            capture_host._completed_process(canonical_bytes(view["processReceipt"]), pin)
        with self.assertRaises(LifecycleError):
            capture_host.recover_job(
                key=self.key,
                model=self.model,
                packet=self.wire,
                receipt=pin,
                export=canonical_bytes(self.document),
                job_root=root / "jobs",
                request=canonical_bytes(request),
                dispatch=self.dispatch,
                preparation=self.admission,
            )

    def test_transport_failure_with_complete_output_is_not_a_review(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = self.job_request()
        pin, view = self.run_stub(root, request, verdict="FAIL")
        self.assertTrue(view["result"]["blockingEligible"])
        self.assertEqual(view["processReceipt"]["status"], "PASS")
        with self.assertRaises(LifecycleError):
            capture_host.recover_job(
                key=self.key,
                model=self.model,
                packet=self.wire,
                receipt=pin,
                export=canonical_bytes(self.document),
                job_root=root / "jobs",
                request=canonical_bytes(request),
                dispatch=self.dispatch,
                preparation=self.admission,
            )

    def test_refuse_reused_export_before_dispatch(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old = scratch / "review.atif.json"
        old.write_bytes(b"previous")
        args = self.approved(root, self.job_request(), ReviewCommand(root / "devin", "3000.18.13", self.model.uid))
        launch = Mock(side_effect=AssertionError("unexpected launch"))
        with self.assertRaises(LifecycleError):
            capture_host.capture_job(
                **args, model=self.model, scratch=scratch, session_hash=self.pin.session, isolated_runner=launch
            )
        launch.assert_not_called()
        self.assertEqual(old.read_bytes(), b"previous")
        self.assertEqual(args["preparation"].journal.snapshot("run").active_reservations, 0)

    @unittest.skipUnless(os.name == "posix", "Executable fixture uses a POSIX interpreter line")
    def test_unmodified_template_to_recovered_import(self):
        for fault in ("missing", "wrong", "session", None):
            with self.subTest(fault=fault):
                self.check_template(fault)

    def cli_assignment(self, root, phase="plan-review"):
        from tests.cli.helpers import _run_cli

        intake = root / "intake.json"
        profile = root / "profile.json"
        packet = root / "packet.json"
        intake.write_bytes(
            canonical_bytes(
                dict(
                    schemaVersion="agent-adapter-task-start-receipt.v1",
                    status="REVIEW_REQUIRED",
                    adapterId="codex",
                    input=dict(label="task.md"),
                    receiptDigest="a" * 64,
                )
            )
        )
        code, self.profile = _run_cli(["review-mesh", "profile", "--allow-live-calls", "--out", str(profile)])
        self.assertEqual(code, 0)
        ids = self.route.identities()
        code, doc = _run_cli(
            [
                "review-mesh",
                "assign",
                "--intake",
                str(intake),
                "--profile",
                str(profile),
                "--mode",
                "leader-draft-multi-review" if phase == "plan-review" else "implementation-audit-panel",
                "--phase",
                phase,
                "--assignment-id",
                "RM-1",
                "--reviewer-id",
                "rev",
                "--reviewer-role",
                "plan-reviewer" if phase == "plan-review" else "implementation-auditor",
                "--reviewer-host-identity-hash",
                ids["hostIdentityHash"],
                "--reviewer-model-identity-hash",
                ids["modelIdentityHash"],
                "--out",
                str(packet),
            ]
        )
        self.assertEqual(code, 0)
        self.wire = canonical_bytes(doc)
        self.key = runner.Key(doc["assignment"]["assignmentDigest"], doc["packetDigest"], self.route.digest())
        return dict(packet=packet.read_bytes(), profile=profile.read_bytes())

    @unittest.skipUnless(os.name == "posix", "Executable fixture uses a POSIX interpreter line")
    def test_implementation_engines(self):
        for engine in ("ars", "builtin"):
            with self.subTest(engine=engine):
                self.check_template(None, engine)

    @unittest.skipUnless(os.name == "posix", "Executable fixture uses a POSIX interpreter line")
    def test_changed_procedure_before_final_preflight(self):
        self.check_template(None, "drift")

    @unittest.skipUnless(os.name == "posix", "Executable fixture uses a POSIX interpreter line")
    def test_failed_delivery_preserved_on_replay(self):
        self.check_template(None, "absent")

    @unittest.skipUnless(os.name == "posix", "Executable fixture uses a POSIX interpreter line")
    def test_devin_listing_failure_preserves_export(self):
        for failure in ("unlisted", "unavailable", "mismatch"):
            with self.subTest(failure=failure):
                self.check_template(None, failure)

    def check_template(self, fault, engine=None):
        import shlex

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        scratch = home / "empty"
        scratch.mkdir(mode=0o700)
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = (
            self.cli_assignment(root, "implementation-audit" if engine else "plan-review")
            if fault is None
            else dict(packet=self.wire, profile=canonical_bytes(self.profile))
        )
        binary = root / "devin"
        # The synthetic export must contain the actual stdin bytes, not a copy from the host.
        doc = deepcopy(self.document)
        user = 1 if engine else 0
        load_rule = ""
        if engine:
            doc["steps"][0]["source"] = "system"
            doc["steps"][1]["source"] = "user"
            load_rule = (
                "rule=pathlib.Path('../.windsurf/rules/approved.md').read_bytes(); "
                "doc['steps'][0]['message']=rule.split(b'---\\n',2)[2].decode(); "
            )
        if engine == "absent":
            load_rule = "doc['steps'][0]['message']='unrelated'; "
        doc["steps"][0]["message"] = None
        doc["steps"][user]["message"] = None
        script = (
            "import sys,json,pathlib; "
            f"doc={doc!r}; {load_rule}"
            f"doc['steps'][{user}]['message']=sys.stdin.buffer.read().decode(); "
            "assert sys.argv[sys.argv.index('--model')+1]==doc['steps'][-1]['model_name']; "
            "out=pathlib.Path(sys.argv[sys.argv.index('--export')+1]); "
            "out.open('xb').write(json.dumps(doc,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()); "
            "sys.stdout.buffer.write(doc['steps'][-1]['message'].encode()+b'\\n')"
        )
        binary.write_text(
            "#!/bin/sh\nexec " + shlex.join([sys.executable, "-I", "-S", "-c", script]) + ' "$@"\n', encoding="utf-8"
        )
        binary.chmod(0o700)
        command = ReviewCommand(binary, "3000.18.13", self.model.uid)
        calls = []

        def isolated(argv, **kwargs):
            calls.append(argv)
            accept = kwargs["on_input"]
            if fault == "missing":
                kwargs["on_input"] = lambda _: None
            if fault == "wrong":
                kwargs["on_input"] = lambda event: accept(dict(event, acceptedSha256="0" * 64))
            return run_process(argv, env={}, **kwargs)

        from tools.live_hosts.review_mesh_host import HostRunner, Launch

        engines = None
        evidence = {}
        unused = Mock(side_effect=AssertionError("unexpected engine"))
        if engine:
            from tools.live_hosts.review_policy import ReviewEngines, ReviewProcedure

            def installed(argv, *, procedure, **kwargs):
                self.assertEqual(procedure.name, "ars-review-implementation" if engine == "ars" else "alk-verify")
                self.assertIn(b"name: " + procedure.name.encode(), procedure.skill)
                if engine == "ars":
                    self.assertTrue(procedure.boundary)
                return isolated(argv, **kwargs)

            plugin = Path(self.enterContext(tempfile.TemporaryDirectory()))

            def bind(name, process):
                folder = plugin / "skills" / name
                folder.mkdir(parents=True)
                (folder / "SKILL.md").write_text(f"---\nname: {name}\n---\nReview")
                if name == "ars-review-implementation":
                    (folder / "references").mkdir()
                    (folder / "references/boundary.md").write_bytes(b"Scope")
                return ReviewProcedure.load(plugin, name, process)

            config = root / ".alk/config.toml"
            config.parent.mkdir()
            settings = '[review]\nengine="auto"'
            config.write_text(settings)
            engines = ReviewEngines(
                author=runner.Route("other", "author", "high", True),
                builtin=bind("alk-verify", unused if engine == "ars" else installed),
                ars=bind("ars-review-implementation", installed) if engine == "ars" else None,
            )
            selected, pin = engines.select(root, self.route, self.profile["crossCheckProfile"]["independencePolicy"])
            evidence["reviewPolicy"] = pin
            rule = home / ".windsurf/rules/approved.md"
            rule.parent.mkdir(parents=True)
            rule.write_bytes(selected.files.devin_rule())
            evidence["devinSoleRuleDigest"] = sha256_hex(rule.read_bytes())
            evidence["freshSessionStore"] = True
        row = self.devin_row(scratch)
        failures = {
            "unlisted": b"[]",
            "unavailable": OSError("listing unavailable"),
            "mismatch": canonical_bytes([dict(row, id="another", short_id="another")]),
        }
        reader = Mock(side_effect=[b"[]", failures.get(engine, canonical_bytes([row]))])
        args = self.approved(root, self.job_request(), command, **evidence)
        host = HostRunner(
            root=private,
            access=lambda: True,
            approved_digest=self.key.packet,
            model=self.model,
            command=command,
            request=args["request"],
            job_root=args["job_root"],
            preparation=args["preparation"],
            devin_approval=(selected.files, canonical_bytes(args["qualification"]())) if engine else None,
        )
        launch = Launch(
            repository_root=root,
            scratch=scratch,
            source_pins=self.sources,
            admit=lambda: not calls,
            qualification=args["qualification"],
            isolated_runner=unused if engine else isolated,
            engines=engines,
            session_hash=None if engine else "0" * 64 if fault == "session" else self.pin.session,
            read_session=reader if engine else None,
        )

        def execute():
            return host.run(**files, launch=launch)

        if engine:
            with self.assertRaisesRegex(LifecycleError, "sole active"):
                host.run(
                    **files,
                    launch=replace(
                        launch, qualification=lambda: dict(args["qualification"](), devinSoleRuleDigest=None)
                    ),
                )
            config.write_text('[review]\nengine="builtin"')
            with self.assertRaises(LifecycleError):
                execute()
            config.write_text(settings)
            with self.assertRaises(LifecycleError):
                host.run(**files, launch=replace(launch, engines=None))
        if fault is None:
            with self.assertRaises(LifecycleError):
                host.run(**files)
            with self.assertRaises(LifecycleError):
                replace(host, approved_digest="0" * 64).run(**files, launch=launch)
            with self.assertRaises(LifecycleError):
                host.run(**files, launch=replace(launch, admit=lambda: False))
            self.assertFalse(list(private.iterdir()))
            self.assertFalse(calls)

        if engine == "absent" or engine in failures:
            failure = "one installed procedure" if engine == "absent" else "session"
            scope = private / self.key.assignment
            with self.assertRaisesRegex(LifecycleError, failure):
                execute()
            export = scratch / "review.atif.json"
            self.assertEqual((scope / "capture/export").read_bytes(), export.read_bytes())
            self.assertTrue((scope / "capture/pins").is_file())
            snapshot = args["preparation"].journal.snapshot("run")
            export.unlink()
            scratch.rmdir()
            binary.unlink()
            config.unlink()
            rule.unlink()
            with self.assertRaisesRegex(LifecycleError, failure):
                host.run(**files)
            self.assertFalse((scope / "import").exists())
            self.assertEqual(reader.call_count, 2)
            self.assertEqual(calls, [command.arguments(self.route)])
            self.assertEqual(snapshot, args["preparation"].journal.snapshot("run"))
            return

        if engine == "drift":
            from agent_lifecycle.adapter_sessions import external_jobs

            original = external_jobs._prepare_external_job

            def change(*args, **kwargs):
                context = original(*args, **kwargs)
                (plugin / "skills/alk-verify/SKILL.md").write_bytes(b"changed")
                return context

            with patch.object(external_jobs, "_prepare_external_job", side_effect=change) as prepare:
                with self.assertRaises(LifecycleError):
                    execute()
                prepare.assert_called_once()
            self.assertFalse(calls)
            return

        if fault:
            for _ in range(2):
                with self.assertRaises(LifecycleError):
                    execute()
            self.assertEqual(calls, [command.arguments(self.route)])
            self.assertFalse((private / self.key.assignment / "import").exists())
            return
        with (
            patch.object(runner, "import_review_mesh_result", side_effect=RuntimeError("interrupted")),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            execute()
        snapshot = args["preparation"].journal.snapshot("run")
        export = scratch / "review.atif.json"
        stored = private / self.key.assignment / "capture"
        self.assertEqual((stored / "export").read_bytes(), export.read_bytes())
        self.assertEqual(json.loads(export.read_bytes())["steps"][user]["message"].encode(), self.wire)
        export.unlink()
        scratch.rmdir()
        binary.unlink()
        for changed in (command._replace(version="0"), command._replace(binary=root / "other" / "devin")):
            with self.assertRaises(LifecycleError):
                replace(host, command=changed).run(**files)
        with self.assertRaises(LifecycleError):
            replace(host, access=lambda: False).run(**files)
        if engine:
            config.unlink()
            rule.unlink()
            (plugin / "skills/alk-verify/SKILL.md").unlink()
            unused.assert_not_called()
            with self.assertRaisesRegex(LifecycleError, "Missing original"):
                replace(host, devin_approval=None).run(**files)
            altered = selected.files._replace(skill=b"changed")
            with self.assertRaisesRegex(LifecycleError, "Changed original"):
                replace(host, devin_approval=(altered, host.devin_approval[1])).run(**files)
        reports = {}
        result = host.run(**files, usage_by_attempt=reports)
        self.assertEqual(result, host.run(**files, launch=launch, usage_by_attempt=reports))
        self.assertEqual(len(reports), 1)
        report = reports[f"{self.key.assignment}-attempt-1"]
        self.assertTrue(report["replayed"])
        self.assertEqual(report["attemptId"], f"{self.key.assignment}-attempt-1")
        self.assertEqual(report["usage"]["inputTokens"], 15000)
        self.assertEqual(report["usage"]["cachedInputTokens"], 12000)
        self.assertEqual(report["usage"]["outputTokens"], 50)
        self.assertEqual(report["usage"]["invocations"], 1)
        self.assertIn(
            dict(code="cross-check-budget-cap-exceeded", field="inputTokens", limit=12000, actual=15000, excess=3000),
            report["warnings"],
        )
        self.assertEqual(reader.call_count, 2 if engine else 0)
        from tests.cli.helpers import _run_cli

        (root / "output.json").write_bytes(self.answer)
        code, manual = _run_cli(
            [
                "review-mesh",
                "import-result",
                "--assignment",
                str(root / "packet.json"),
                "--profile",
                str(root / "profile.json"),
                "--reviewer-output",
                str(root / "output.json"),
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(result, manual)
        self.assertEqual(result["status"], "FAIL")
        self.assertFalse(result["roundParticipation"]["eligible"])
        self.assertEqual(calls, [command.arguments(self.route)])
        self.assertEqual(args["preparation"].journal.snapshot("run"), snapshot)
        self.assertNotIn(str(root).encode(), (stored / "pins").read_bytes())

    def test_capture_and_replay_through_runner(self):
        case = self

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        calls = []
        private = root / "owner"
        private.mkdir(mode=0o700)
        scope = private / self.key.assignment
        capture = scope / "capture/export"
        restored = []
        request = self.job_request()
        attempt = external_job_attempt_path(request, job_root=root / "jobs")
        process = attempt / "process-receipt.json"
        published = scope / "import/result"
        pins = scope / "capture/pins"

        def reload_capture(raw=None, **overrides):
            if raw is None:
                raw = Capture(pins.read_bytes(), capture.read_bytes())
            args = dict(
                key=case.key,
                model=case.model,
                packet=case.wire,
                request=canonical_bytes(request),
                preparation=case.admission,
                job_root=root / "jobs",
            )
            observation = capture_host.restore_capture(raw, **{**args, **overrides})
            restored.append(observation)
            return observation

        def dispatch(wire):
            calls.append(wire)
            case.assertEqual(wire, case.wire)
            pin, view = case.run_stub(root, request)
            case.assertEqual(view["result"]["verdict"], "PASS")
            return capture_host._pack(pin, case.dispatch, canonical_bytes(request), canonical_bytes(case.document))

        def new_owner():
            return FileOwner(private, case.key, case.wire, lambda: True, lambda: not calls, dispatch, reload_capture)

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
            execute(new_owner())
        self.assertTrue(capture.exists())
        self.assertFalse(published.exists())
        # A reopened journal can prove past work without authorizing another launch.
        original = self.admission
        self.assertEqual(original.journal.note_unavailable("run", "op", PROOF), "RECORDED")
        original.journal.close()
        source = Mock(side_effect=AssertionError("unexpected requalification"))
        self.admission = replace(
            self.admission,
            journal=self.enterContext(Journal(root / "usage.db", PROOF)),
            qualify=source,
            clock=lambda: 1001,
        )
        self.admission.require_recorded_dispatch()
        before = self.admission.journal.snapshot("run")
        self.assertEqual(before.active_reservations, 100)
        for _ in range(2):
            owner = new_owner()
            result = execute(owner)
            self.assertEqual(result["status"], "FAIL")
            self.assertFalse(result["roundParticipation"]["eligible"])
        self.assertEqual(calls, [self.wire])
        self.assertEqual(self.admission.journal.snapshot("run"), before)
        self.assertEqual(restored[-1].response, self.answer)
        usage = json.loads(restored[-1].usage)
        self.assertEqual(usage["processReceiptDigest"], json.loads(process.read_bytes())["receiptDigest"])
        self.assertEqual(usage["inputTokens"], 15000)
        self.assertEqual(usage["cachedInputTokens"], 12000)
        self.assertEqual(usage["outputTokens"], 50)
        self.assertNotIn(b"synthetic-1", published.read_bytes())

        source.assert_not_called()
        other = self.enterContext(Journal(root / "other.db", PROOF))
        open_scope(other)
        op = self.admission.operation
        foreign = replace(original, journal=other, operation=replace(op, operation_id="other"))
        foreign.invoke(lambda: None, input_digest=op.input_digest)
        foreign.require_recorded_dispatch()
        with patch.object(
            capture_host, "load_external_job_attempt", side_effect=AssertionError("read before history check")
        ):
            for admission in (
                None,
                foreign,
                replace(self.admission, journal=other),
                replace(self.admission, operation=replace(op, operation_id="other")),
                replace(self.admission, max_prefix_rows=1),
            ):
                with self.assertRaises(LifecycleError):
                    reload_capture(preparation=admission)
        fields = json.loads(pins.read_bytes())
        for change in (
            dict(view_digest="0" * 64),
            dict(operation_digest="0" * 64),
            dict(key=self.key._replace(route="0" * 64)._asdict()),
            dict(session="0" * 64),
            dict(model="0" * 64),
            dict(unexpected=True),
        ):
            with self.assertRaises(LifecycleError):
                reload_capture(Capture(canonical_bytes(dict(fields, **change)), capture.read_bytes()))
        with self.assertRaises(LifecycleError):
            reload_capture(request=canonical_bytes(self.job_request(timeout=True)))
        for name in ("response.stdout", "process-receipt.json", "result.json"):
            with self.subTest(name=name):
                file = attempt / name
                data = file.read_bytes()
                file.unlink()
                with self.assertRaises(LifecycleError):
                    execute(new_owner())
                file.write_bytes(data)
                file.chmod(0o600)
        self.assertEqual(calls, [self.wire])

    def test_owner_pins_and_exact_answer(self):
        for change in (
            dict(process_receipt="0" * 64),
            dict(attempt_id="other"),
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

    def test_process_outcome_required_even_with_valid_digest(self):
        for change in (
            dict(status="FAIL"),
            dict(exitCode=1),
            dict(exitCode=False),
            dict(timedOut=True),
            dict(cancelled=True),
            dict(blockers=[{"code": "blocked"}]),
            dict(retry={"attempted": True, "count": 1, "reason": "again"}),
            dict(operationId="other"),
            dict(attemptId="other"),
            dict(adapterId="other"),
            dict(commandIdentityHash="c" * 64),
            dict(processIdentityHash="e" * 64),
            dict(resources=[]),
            dict(cleanup={"status": "PASS", "attestation": "NOT_STARTED"}),
            dict(cleanup={**self.native["cleanup"], "knownDescendantsGone": False}),
        ):
            with self.subTest(change=change), self.assertRaises(LifecycleError):
                native = {**self.native, **change}
                digest = canonical_digest({k: v for k, v in native.items() if k != "receiptDigest"})
                native["receiptDigest"] = digest
                self.observe(receipt=self.pin._replace(process_receipt=digest), process=canonical_bytes(native))

    def test_windows_job_requires_empty_process_group(self):
        mode = "windows-job"
        group = canonical_digest(dict(mode=mode, processIdentityHash=self.pin.process_hash))
        for active in (0, 1, None, False):
            cleanup = dict(self.native["cleanup"], mode=mode, activeProcessCount=active)
            body = {**self.native, "cleanup": cleanup, "groupIdentityHash": group}
            del body["receiptDigest"]
            digest = canonical_digest(body)
            args = dict(
                receipt=self.pin._replace(process_receipt=digest),
                process=canonical_bytes(dict(body, receiptDigest=digest)),
            )
            with self.subTest(active=active):
                if type(active) is int and active == 0:
                    self.assertEqual(self.observe(**args).response, self.answer)
                else:
                    with self.assertRaises(LifecycleError):
                        self.observe(**args)
