from __future__ import annotations

import unittest

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.external_job_schemas import (
    EXTERNAL_JOB_ARTIFACT_SCHEMA,
    EXTERNAL_JOB_REQUEST_SCHEMA,
    EXTERNAL_JOB_RESULT_SCHEMA,
    EXTERNAL_JOB_STATUS_SCHEMA,
    EXTERNAL_JOB_TRANSITION_VALIDATION_SCHEMA,
    EXTERNAL_JOB_VALIDATION_SCHEMA,
    build_external_job_artifact,
    build_external_job_request,
    build_external_job_result,
    build_external_job_status,
    validate_cumulative_session_usage,
    validate_external_job_artifact,
    validate_external_job_request,
    validate_external_job_result,
    validate_external_job_status,
)
from agent_lifecycle.contracts.schemas import get_schema


def session_fixture() -> tuple[dict, dict, dict]:
    binding = {"sessionDigest": "a" * 64, "sourceRevision": "b" * 40,
               "subjectDigest": "c" * 64, "assignmentDigest": "d" * 64}
    body = {"schemaVersion": "agent-provider-session-usage.v1", **binding,
            "sequence": 1, "sourceArtifactDigest": "e" * 64,
            "usage": {"inputTokens": 150, "cachedInputTokens": 50,
                      "nonCachedInputTokens": 100, "outputTokens": 25,
                      "totalTokens": 175, "invocations": 2, "wallSeconds": 10}}
    receipt = {**body, "receiptDigest": canonical_digest(body)}
    proof = {**binding, "status": "PASS", "provenanceValidated": True,
             "sourceArtifactDigest": receipt["sourceArtifactDigest"], "receiptDigest": receipt["receiptDigest"]}
    return receipt, binding, proof


class CumulativeSessionUsageTests(unittest.TestCase):
    def test_result_observation_requires_settled_matching_semantics_but_retains_negative_verdict(self) -> None:
        from copy import deepcopy

        request = ExternalJobContractTests._request()
        observation = {"subjectDigest": "c" * 64, "assignmentDigest": "d" * 64,
                       "requestDigest": request["requestDigest"], "attempt": request["attempt"],
                       "deliveryAttempt": 1, "semanticRound": 1, "remoteState": "TERMINAL",
                       "localState": "COMPLETE", "semanticStatus": "PASS",
                       "responseDigest": "7" * 64, "sessionUsage": None}
        status = ExternalJobContractTests._status(request)
        status["observation"] = observation
        status["statusDigest"] = canonical_digest({k: v for k, v in status.items() if k != "statusDigest"})
        result = build_external_job_result(result_id="observed", request=request, status=status,
                                           verdict="PASS", complete=True, artifacts=[], output_digest="7" * 64,
                                           output_bytes=42)
        for semantic, remote, local in (("FAIL", "TERMINAL", "COMPLETE"),
                                       ("UNAVAILABLE", "TERMINAL", "COMPLETE"),
                                       ("INCOMPLETE", "TERMINAL", "COMPLETE"),
                                       ("PASS", "RUNNING", "PENDING"), ("PASS", "UNKNOWN", "PENDING")):
            candidate_status = deepcopy(status)
            candidate_status["observation"].update(semanticStatus=semantic, remoteState=remote, localState=local)
            candidate_status["statusDigest"] = canonical_digest({
                k: v for k, v in candidate_status.items() if k != "statusDigest"
            })
            candidate = deepcopy(result)
            candidate["observation"] = deepcopy(candidate_status["observation"])
            candidate["statusDigest"] = candidate_status["statusDigest"]
            candidate["resultDigest"] = canonical_digest({k: v for k, v in candidate.items() if k != "resultDigest"})
            self.assertEqual(validate_external_job_result(candidate, request=request, status=candidate_status)["status"], "FAIL")
            with self.assertRaises(LifecycleError):
                build_external_job_result(result_id="contradictory", request=request, status=candidate_status,
                                          verdict="PASS", complete=True, artifacts=[],
                                          output_digest="7" * 64, output_bytes=42)
        negative = deepcopy(status)
        negative["observation"]["semanticStatus"] = "FAIL"
        negative["statusDigest"] = canonical_digest({k: v for k, v in negative.items() if k != "statusDigest"})
        result = build_external_job_result(result_id="negative", request=request, status=negative,
                                           verdict="FAIL", complete=True, artifacts=[], output_digest="7" * 64,
                                           output_bytes=42)
        self.assertTrue(result["blockingEligible"])
        self.assertEqual(result["verdict"], "FAIL")

    def test_unsettled_status_and_unavailable_incomplete_result_never_qualify(self) -> None:
        request = ExternalJobContractTests._request()
        status = ExternalJobContractTests._status(request)
        status["observation"] = {"subjectDigest": "c" * 64, "assignmentDigest": "d" * 64,
                                 "requestDigest": request["requestDigest"], "attempt": request["attempt"],
                                 "deliveryAttempt": 1, "semanticRound": 1, "remoteState": "UNKNOWN",
                                 "localState": "LOST", "semanticStatus": "UNAVAILABLE",
                                 "responseDigest": None, "sessionUsage": None}
        status["statusDigest"] = canonical_digest({k: v for k, v in status.items() if k != "statusDigest"})
        validation = validate_external_job_status(status, request=request)
        self.assertEqual(validation["status"], "PASS")
        self.assertFalse(validation["blockingEligible"])
        status["state"] = "FAILED"
        status["statusDigest"] = canonical_digest({k: v for k, v in status.items() if k != "statusDigest"})
        result = build_external_job_result(result_id="unavailable", request=request, status=status,
                                           verdict="NO_FINAL_VERDICT", complete=False, artifacts=[],
                                           output_digest=None, output_bytes=0)
        self.assertFalse(result["blockingEligible"])

    def test_qualified_cumulative_values_enforce_whole_session_cap(self) -> None:
        receipt, binding, proof = session_fixture()
        self.assertEqual(validate_cumulative_session_usage(receipt, binding=binding, qualification=proof,
                                                         limits={"totalTokens": 175})["status"], "PASS")
        self.assertEqual(validate_cumulative_session_usage(receipt, binding=binding, qualification=proof,
                                                         limits={"totalTokens": 174})["status"], "FAIL")
        self.assertEqual(get_schema("agent-provider-session-usage.v1")["$id"], "agent-provider-session-usage.v1")

    def test_qualified_partial_session_preserves_unknown_and_checks_observed_bounds(self) -> None:
        for usage in ({}, {"inputTokens": None}, {"cachedInputTokens": 30, "outputTokens": 6, "invocations": 0}):
            with self.subTest(usage=usage):
                receipt, binding, proof = session_fixture()
                fields = set(receipt["usage"])
                receipt["usage"] = dict(usage)
                receipt["receiptDigest"] = canonical_digest({k: v for k, v in receipt.items() if k != "receiptDigest"})
                proof["receiptDigest"] = receipt["receiptDigest"]
                check = validate_cumulative_session_usage(
                    receipt, binding=binding, qualification=proof, limits={"totalTokens": 36}
                )
                self.assertEqual(check["status"], "PASS", check)
                self.assertEqual(receipt["usage"], usage)
                self.assertEqual(check["usage"], {k: usage.get(k) for k in fields})
                self.assertEqual(
                    check["warnings"],
                    [
                        {
                            "code": "session-usage-unavailable",
                            "fields": sorted(k for k in fields if usage.get(k) is None),
                        }
                    ],
                )
                self.assertEqual(validate_cumulative_session_usage(receipt, binding=binding)["status"], "FAIL")
                if usage.get("cachedInputTokens") == 30:
                    limited = validate_cumulative_session_usage(
                        receipt, binding=binding, qualification=proof, limits={"totalTokens": 35}
                    )
                    self.assertEqual(limited["status"], "FAIL")

    def test_partial_session_limits_apply_together_without_guessing_the_cache_split(self) -> None:
        receipt, binding, proof = session_fixture()
        receipt["usage"] = {"inputTokens": 150}
        receipt["receiptDigest"] = canonical_digest({k: v for k, v in receipt.items() if k != "receiptDigest"})
        proof["receiptDigest"] = receipt["receiptDigest"]
        for cap, expected in ((99, "FAIL"), (100, "PASS")):
            check = validate_cumulative_session_usage(
                receipt,
                binding=binding,
                qualification=proof,
                limits={"cachedInputTokens": 50, "nonCachedInputTokens": cap},
            )
            self.assertEqual(check["status"], expected)
            self.assertIsNone(check["usage"]["cachedInputTokens"])

    def test_partial_session_still_requires_consistent_counters(self) -> None:
        for usage in (
            {"totalTokens": 3, "cachedInputTokens": 2, "outputTokens": 2},
            {"inputTokens": 5, "nonCachedInputTokens": 6},
            {"inputTokens": False},
            {"inputTokens": -1},
            {"unknownKey": None},
            {"wallSeconds": "1"},
        ):
            with self.subTest(usage=usage):
                receipt, binding, proof = session_fixture()
                receipt["usage"] = usage
                receipt["receiptDigest"] = canonical_digest({k: v for k, v in receipt.items() if k != "receiptDigest"})
                proof["receiptDigest"] = receipt["receiptDigest"]
                check = validate_cumulative_session_usage(receipt, binding=binding, qualification=proof)
                self.assertEqual(check["status"], "FAIL")

    def test_digest_or_legacy_zero_cannot_attest_missing_usage(self) -> None:
        receipt, binding, _ = session_fixture()
        for candidate in (receipt, {"usage": {"reportedTokens": 0}}):
            self.assertEqual(validate_cumulative_session_usage(candidate, binding=binding)["status"], "FAIL")

    def test_missing_cumulative_measurement_warns_without_resetting_known_floor(self) -> None:
        first, binding, proof = session_fixture()

        def sample(seq, usage, previous, limits=None):
            body = {k: v for k, v in first.items() if k != "receiptDigest"}
            body.update(sequence=seq, usage=usage)
            receipt = {**body, "receiptDigest": canonical_digest(body)}
            check = validate_cumulative_session_usage(
                receipt, binding=binding, qualification=dict(proof, receiptDigest=receipt["receiptDigest"]),
                previous=previous, limits=limits,
            )
            return receipt, check

        for usage in ({}, {"inputTokens": None}, {"outputTokens": None}):
            gap, result = sample(2, usage, first)
            self.assertEqual(result["status"], "PASS", result)
            self.assertFalse(result["authorityClaimed"])
            self.assertEqual(result["knownUsageFloor"], first["usage"])
            self.assertIsNone(result["usage"]["outputTokens"])
            self.assertEqual(result["warnings"][0]["code"], "session-usage-unavailable")
            self.assertEqual(gap["usage"], usage)
            for value, status in ((149, "FAIL"), (150, "PASS"), (151, "PASS")):
                _, restored = sample(3, {"inputTokens": value}, [first, gap])
                self.assertEqual(restored["status"], status, restored)
            _, capped = sample(3, {}, [first, gap], {"totalTokens": 174})
            self.assertEqual(capped["status"], "FAIL")
            _, stale = sample(2, {}, [first, gap])
            self.assertEqual(stale["status"], "FAIL")

    def test_reset_decrease_wrong_session_and_invalid_fields_refuse(self) -> None:
        from copy import deepcopy

        for change in ("reset", "decrease", "wrong-session", "cache", "bool"):
            receipt, binding, proof = session_fixture()
            previous = deepcopy(receipt)
            receipt["sequence"] = 2
            if change == "reset":
                receipt["sequence"] = 0
            elif change == "decrease":
                receipt["usage"]["invocations"] = 1
            elif change == "wrong-session":
                receipt["sessionDigest"] = "f" * 64
            elif change == "cache":
                receipt["usage"]["cachedInputTokens"] = 151
            else:
                receipt["usage"]["invocations"] = True
            receipt["receiptDigest"] = canonical_digest({k: v for k, v in receipt.items() if k != "receiptDigest"})
            proof["receiptDigest"] = receipt["receiptDigest"]
            check = validate_cumulative_session_usage(receipt, binding=binding, qualification=proof, previous=previous)
            self.assertEqual(check["status"], "FAIL", change)

    def test_delivery_recovery_is_separate_from_semantic_round_and_result_binding(self) -> None:
        request = ExternalJobContractTests._request()
        request["sourceRevision"] = "b" * 40
        request["requestDigest"] = canonical_digest({k: v for k, v in request.items() if k != "requestDigest"})
        session, _, _ = session_fixture()
        observation = {"subjectDigest": "c" * 64, "assignmentDigest": "d" * 64,
                       "requestDigest": request["requestDigest"], "attempt": request["attempt"],
                       "deliveryAttempt": 2, "semanticRound": 1, "remoteState": "TERMINAL",
                       "localState": "RECOVERED", "semanticStatus": "PASS",
                       "responseDigest": "7" * 64, "sessionUsage": session}
        original = ExternalJobContractTests._status(request)
        status = build_external_job_status(
            request=request, state="SUCCEEDED", sequence=3, observed_at=original["observedAt"],
            started_at=original["startedAt"], ended_at=original["endedAt"],
            usage=original["usage"], process_cleanup_status="PASS", observation=observation,
        )
        result = build_external_job_result(result_id="recovered", request=request, status=status,
                                           verdict="PASS", complete=True, artifacts=[],
                                           output_digest="7" * 64, output_bytes=42)
        self.assertEqual(result["observation"]["semanticRound"], 1)
        self.assertEqual(result["observation"]["deliveryAttempt"], 2)
        result["observation"]["assignmentDigest"] = "f" * 64
        result["resultDigest"] = canonical_digest({k: v for k, v in result.items() if k != "resultDigest"})
        self.assertEqual(validate_external_job_result(result, request=request, status=status)["status"], "FAIL")


class ExternalJobContractTests(unittest.TestCase):
    def test_external_job_contracts_are_registered(self) -> None:
        for schema_id in (
            EXTERNAL_JOB_REQUEST_SCHEMA,
            EXTERNAL_JOB_STATUS_SCHEMA,
            EXTERNAL_JOB_ARTIFACT_SCHEMA,
            EXTERNAL_JOB_RESULT_SCHEMA,
            EXTERNAL_JOB_VALIDATION_SCHEMA,
            EXTERNAL_JOB_TRANSITION_VALIDATION_SCHEMA,
        ):
            self.assertEqual(get_schema(schema_id)["$id"], schema_id)

    def test_complete_result_is_source_bound_and_blocking_eligible(self) -> None:
        request = self._request()
        status = self._status(request)
        artifact = build_external_job_artifact(
            request=request,
            artifact_id="summary",
            media_type="application/json",
            bytes_count=42,
            sha256="6" * 64,
            locator="artifacts/summary.json",
        )
        result = build_external_job_result(
            result_id="result-1",
            request=request,
            status=status,
            verdict="PASS",
            complete=True,
            artifacts=[artifact],
            output_digest="7" * 64,
            output_bytes=42,
        )

        self.assertEqual(validate_external_job_request(request)["status"], "PASS")
        self.assertEqual(validate_external_job_status(status, request=request)["status"], "PASS")
        validation = validate_external_job_result(result, request=request, status=status)
        self.assertEqual(validation["status"], "PASS")
        self.assertTrue(validation["blockingEligible"])

    def test_parent_lineage_and_contract_digest_fail_closed(self) -> None:
        request = self._request()
        request["parentJobId"] = "parent-1"
        request["requestDigest"] = canonical_digest({k: v for k, v in request.items() if k != "requestDigest"})

        validation = validate_external_job_request(request)

        self.assertEqual(validation["status"], "FAIL")
        self.assertIn("external-job-parent-lineage-invalid", self._codes(validation))
        request["jobId"] = "../job"
        self.assertIn("external-job-job-id-invalid", self._codes(validate_external_job_request(request)))

    def test_artifact_locator_is_relative_and_attempt_scoped_by_caller(self) -> None:
        request = self._request()
        artifact = build_external_job_artifact(
            request=request,
            artifact_id="summary",
            media_type="text/plain",
            bytes_count=4,
            sha256="6" * 64,
            locator="artifacts/attempt-1/summary.txt",
        )
        self.assertEqual(validate_external_job_artifact(artifact, request=request)["status"], "PASS")

        for locator in ("../summary.txt", "/tmp/summary.txt", "outputs/summary.txt"):
            with self.subTest(locator=locator), self.assertRaises(LifecycleError):
                build_external_job_artifact(
                    request=request,
                    artifact_id="summary",
                    media_type="text/plain",
                    bytes_count=4,
                    sha256="6" * 64,
                    locator=locator,
                )

    def test_no_final_verdict_and_partial_output_have_no_acceptance_effect(self) -> None:
        request = self._request()
        status = self._status(request, state="EXPIRED", cleanup="PASS")
        result = build_external_job_result(
            result_id="result-expired",
            request=request,
            status=status,
            verdict="NO_FINAL_VERDICT",
            complete=False,
            artifacts=[],
            output_digest=None,
            output_bytes=0,
            blockers=[{"code": "external-job-timeout"}],
        )

        validation = validate_external_job_result(result, request=request, status=status)

        self.assertEqual(validation["status"], "PASS")
        self.assertFalse(validation["blockingEligible"])
        self.assertFalse(result["blockingEligible"])

    def test_only_optional_provider_metrics_may_be_unknown(self) -> None:
        request = self._request()
        for name in ("reportedTokens", "costMicros"):
            status = self._status(request)
            status["usage"][name] = None
            self._redigest(status, "statusDigest")
            self.assertEqual(validate_external_job_status(status, request=request)["status"], "PASS")
        for name, value in (
            ("outputBytes", None),
            ("artifactBytes", None),
            ("wallMilliseconds", None),
            ("reportedTokens", False),
            ("costMicros", -1),
            ("costMicros", "0"),
        ):
            status = self._status(request)
            status["usage"][name] = value
            self._redigest(status, "statusDigest")
            validation = validate_external_job_status(status, request=request)
            self.assertIn("external-job-usage-invalid", self._codes(validation))

    def test_usage_and_artifact_limits_are_enforced_after_digest_rebinding(self) -> None:
        request = self._request()
        status = self._status(request)
        status["usage"]["reportedTokens"] = request["limits"]["maxReportedTokens"] + 1
        self._redigest(status, "statusDigest")
        validation = validate_external_job_status(status, request=request)
        self.assertIn("external-job-token-limit-exceeded", self._codes(validation))

        clean_status = self._status(request)
        artifact = build_external_job_artifact(
            request=request,
            artifact_id="large",
            media_type="application/octet-stream",
            bytes_count=request["limits"]["maxArtifactBytes"] + 1,
            sha256="6" * 64,
            locator="artifacts/large.bin",
        )
        with self.assertRaises(LifecycleError):
            build_external_job_result(
                result_id="result-large",
                request=request,
                status=clean_status,
                verdict="PASS",
                complete=True,
                artifacts=[artifact],
                output_digest=None,
                output_bytes=0,
            )

    def test_status_and_result_replay_are_rejected(self) -> None:
        request = self._request()
        status = self._status(request)
        stale_request = {**request, "sourceSnapshotDigest": "9" * 64}
        self._redigest(stale_request, "requestDigest")
        self.assertIn(
            "external-job-status-lineage-mismatch",
            self._codes(validate_external_job_status(status, request=stale_request)),
        )

        result = build_external_job_result(
            result_id="result-1",
            request=request,
            status=status,
            verdict="PASS",
            complete=True,
            artifacts=[],
            output_digest=None,
            output_bytes=0,
        )
        result["statusDigest"] = "8" * 64
        self._redigest(result, "resultDigest")
        self.assertIn(
            "external-job-result-status-mismatch",
            self._codes(validate_external_job_result(result, request=request, status=status)),
        )

    def test_attempt_limit_and_artifact_request_binding_are_enforced(self) -> None:
        with self.assertRaises(LifecycleError):
            self._request(attempt=4, max_attempts=3)
        request = self._request()
        artifact = build_external_job_artifact(
            request=request,
            artifact_id="bound",
            media_type="text/plain",
            bytes_count=1,
            sha256="6" * 64,
            locator="artifacts/bound.txt",
        )
        other = self._request(job_id="other")
        validation = validate_external_job_artifact(artifact, request=other)
        self.assertIn("external-job-artifact-lineage-mismatch", self._codes(validation))

    def test_acceptance_effect_requires_source_context_and_clean_status(self) -> None:
        request = self._request()
        clean = self._status(request)
        result = build_external_job_result(
            result_id="result-context",
            request=request,
            status=clean,
            verdict="PASS",
            complete=True,
            artifacts=[],
            output_digest=None,
            output_bytes=0,
        )
        context_free = validate_external_job_result(result)
        self.assertIn("external-job-result-source-context-required", self._codes(context_free))
        self.assertFalse(validate_external_job_status(clean)["blockingEligible"])
        unclean = self._status(request, cleanup="FAIL")
        validation = validate_external_job_status(unclean, request=request)
        self.assertEqual(validation["status"], "PASS")
        self.assertFalse(validation["blockingEligible"])

    def test_registered_schema_bounds_cover_builder_output(self) -> None:
        status = get_schema(EXTERNAL_JOB_STATUS_SCHEMA)["properties"]
        request = get_schema(EXTERNAL_JOB_REQUEST_SCHEMA)["properties"]
        child = status["children"]["items"]["properties"]
        self.assertEqual(status["startedAt"]["maxLength"], 8192)
        self.assertEqual(status["sequence"]["maximum"], 10**9)
        self.assertEqual(request["parentJobId"]["maxLength"], 8192)
        self.assertEqual(child["attempt"]["maximum"], 1000)

    @staticmethod
    def _request(
        *, job_id: str = "job-1", attempt: int = 1, max_attempts: int = 3, parent: dict | None = None
    ) -> dict:
        return build_external_job_request(
            job_id=job_id,
            attempt=attempt,
            parent_job_id=parent["jobId"] if parent else None,
            parent_attempt=parent["attempt"] if parent else None,
            parent_request_digest=parent["requestDigest"] if parent else None,
            adapter_id="synthetic",
            operation="review",
            execution_kind="PROCESS",
            descriptor_digest="1" * 64,
            plan_digest="2" * 64,
            plan_lock_digest="3" * 64,
            source_revision="0123456789abcdef",
            source_snapshot_digest="4" * 64,
            limits={
                "maxWallSeconds": 60,
                "maxAttempts": max_attempts,
                "maxOutputBytes": 1024,
                "maxArtifactBytes": 1024,
                "maxArtifacts": 4,
                "maxCostMicros": 1_000_000,
                "maxReportedTokens": 10_000,
                "cancelGraceSeconds": 2,
            },
        )

    @staticmethod
    def _status(request: dict, *, state: str = "SUCCEEDED", cleanup: str = "PASS") -> dict:
        return build_external_job_status(
            request=request,
            state=state,
            sequence=2,
            observed_at="2026-08-26T03:30:02Z",
            started_at="2026-08-26T03:30:00Z",
            ended_at="2026-08-26T03:30:02Z",
            process_cleanup_status=cleanup,
            usage={"wallMilliseconds": 2000, "outputBytes": 42, "artifactBytes": 42},
        )

    @staticmethod
    def _redigest(value: dict, field: str) -> None:
        value[field] = canonical_digest({key: item for key, item in value.items() if key != field})

    @staticmethod
    def _codes(validation: dict) -> set[str]:
        return {item["code"] for item in validation["blockers"]}


if __name__ == "__main__":
    unittest.main()
