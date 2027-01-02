"""An adapter's explicit non-verdict survives terminal storage and retrieval."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.adapter_sessions.external_jobs import (
    load_external_job_attempt,
    recover_external_job_attempt,
    run_external_job,
)
from agent_lifecycle.adapter_sessions.process import run_process
from agent_lifecycle.contracts import LifecycleError, canonical_bytes
from agent_lifecycle.contracts.external_job_schemas import validate_external_job_result
from tests.adapter_sessions.test_external_jobs import _request


class ReviewFailureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "jobs"

    def check_failure(self, request, view, reason):
        result = view["result"]
        self.assertIn(reason, [r["code"] for r in result["blockers"]])
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual(result["verdict"], "NO_FINAL_VERDICT")
        self.assertFalse(result["complete"])
        self.assertFalse(result["blockingEligible"])
        validation = validate_external_job_result(result, request=request, status=view["jobStatus"])
        self.assertEqual(validation["status"], "PASS", validation)
        self.assertEqual(load_external_job_attempt(request, job_root=self.root), view)
        with self.assertRaises(LifecycleError) as caught:
            recover_external_job_attempt(request, job_root=self.root)
        self.assertEqual(caught.exception.code, "REVIEW_ROUTE_SUSPENDED")

    def test_runner_reports_refusal_despite_zero_exit(self):
        for index, (signal, reason, tokens) in enumerate(
            (
                ("PROVIDER_REFUSED", "adapter-provider-refused", None),
                ("ADAPTER_SETUP_FAILED", "adapter-setup-failed", 17),
                (None, "adapter-review-failure-invalid", 0),
                ({"private": "sensitive detail"}, "adapter-review-failure-invalid", None),
            )
        ):
            with self.subTest(reason=reason):
                request = _request(f"review-{index}")

                def runner(*args, failure=signal, **kwargs):
                    return dict(run_process(*args, **kwargs), reviewFailure=failure)

                view = run_external_job(
                    request,
                    [sys.executable, "-c", "print('PASS')"],
                    process_runner=runner,
                    env=dict(os.environ),
                    job_root=self.root,
                    reported_tokens=tokens,
                )
                self.assertEqual(view["processReceipt"]["exitCode"], 0)
                self.check_failure(request, view, reason)
                self.assertEqual(view["result"]["usage"]["reportedTokens"], tokens)
                self.assertNotIn(b"sensitive detail", canonical_bytes(view))

    def test_missing_executable_preserves_native_start_failure(self):
        request = _request("missing")
        view = run_external_job(request, [str(self.root / "does-not-exist")], env={}, job_root=self.root)
        self.check_failure(request, view, "adapter-process-start-failed")

    def test_no_refusal_inferred_from_output_or_exit_code(self):
        for code in (0, 75):
            request = _request(f"text-{code}")
            view = run_external_job(
                request,
                [sys.executable, "-c", f"print('PROVIDER_REFUSED');exit({code})"],
                env=dict(os.environ),
                job_root=self.root,
            )
            self.assertEqual(view["result"]["state"], "SUCCEEDED" if code == 0 else "FAILED")
            self.assertNotIn("adapter-provider-refused", [b["code"] for b in view["result"]["blockers"]])

    def test_refusal_survives_blocker_cap_and_forbids_transient_retry(self):
        from unittest.mock import Mock

        def runner(*args, **kwargs):
            process = run_process(*args, **kwargs)
            process["blockers"].extend({"code": f"other-{n}"} for n in range(130))
            return dict(process, reviewFailure="PROVIDER_REFUSED")

        request = _request("refused")
        view = run_external_job(
            request,
            [sys.executable, "-c", "raise SystemExit(75)"],
            env=dict(os.environ),
            job_root=self.root,
            process_runner=runner,
        )
        self.check_failure(request, view, "adapter-provider-refused")
        self.assertEqual(len(view["result"]["blockers"]), 128)
        preparation = Mock()
        with self.assertRaises(LifecycleError) as caught:
            run_external_job(
                _request("refused", attempt=2), ["never"], env={}, job_root=self.root, preparation=preparation
            )
        self.assertEqual(caught.exception.code, "REVIEW_ROUTE_SUSPENDED")
        preparation.check_retry.assert_not_called()
        preparation.invoke.assert_not_called()

    def test_real_review_failure_is_a_verdict(self):
        view = run_external_job(
            _request("verdict"),
            [sys.executable, "-c", "pass"],
            env=dict(os.environ),
            job_root=self.root,
            verdict="FAIL",
        )
        self.assertEqual(view["result"]["state"], "SUCCEEDED")
        self.assertEqual(view["result"]["verdict"], "FAIL")
        self.assertTrue(view["result"]["complete"])
