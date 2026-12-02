from __future__ import annotations

import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
TOOLS_RELEASE = ROOT / "tools" / "release"

import sys

sys.path.insert(0, str(TOOLS_RELEASE))

from validate_ci_security import FAST_CI_JOBS, validate_ci_security  # noqa: E402

SECURITY_STEP = '"$CELL_VENV_PYTHON" -m unittest discover -s tests/security -t . -v'
TIMING_UPLOAD_STEP = "      - name: Retain test timing evidence\n"
QUALIFICATION_STEP = (
    "      - name: Record complete suite evidence\n"
    '        run: python tools/ci/qualify_pr_evidence.py record --role ci --cell "fast"\n'
)


class CiSecurityValidatorTests(unittest.TestCase):
    def test_current_ci_and_test_loader_pass(self) -> None:
        result = validate_ci_security(
            workflow_root=ROOT / ".github/workflows", tests_root=ROOT / "tests", repository_root=ROOT
        )

        self.assertEqual(result["status"], "PASS", result["blockers"])
        self.assertEqual(result["loader"]["loaderErrors"], [])
        self.assertGreaterEqual(result["loader"]["discoveredCaseCount"], result["loader"]["expectedCaseCount"])
        self.assertEqual(result["testInventory"]["topLevelFunctionCount"], 0)
        self.assertTrue(all(item["status"] == "PASS" for item in result["mutationChecks"]))

    def test_missing_action_pin_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workflow_root = Path(tmp) / "workflows"
            workflow_root.mkdir()
            workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
            mutated_workflow = re.sub(
                r"(?m)^(\s*-\s+uses:\s+actions/checkout)@[^\s#]+",
                r"\1@v5",
                workflow,
                count=1,
            )
            (workflow_root / "ci.yml").write_text(mutated_workflow, encoding="utf-8")
            result = validate_ci_security(workflow_root=workflow_root, tests_root=ROOT / "tests", repository_root=ROOT)

        self.assertEqual(result["status"], "FAIL")
        self.assertIn("action-reference-not-immutable", {item["code"] for item in result["blockers"]})

    def test_mixed_codeql_action_revisions_are_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workflow_root = Path(tmp) / "workflows"
            workflow_root.mkdir()
            workflow = (ROOT / ".github/workflows/codeql.yml").read_text(encoding="utf-8")
            mutated_workflow = re.sub(
                r"(?m)^(\s*-\s+uses:\s+github/codeql-action/analyze)@[0-9a-f]{40}",
                rf"\1@{'0' * 40}",
                workflow,
                count=1,
            )
            (workflow_root / "codeql.yml").write_text(mutated_workflow, encoding="utf-8")
            result = validate_ci_security(workflow_root=workflow_root, tests_root=ROOT / "tests", repository_root=ROOT)

        self.assertEqual(result["status"], "FAIL")
        self.assertIn("codeql-action-revision-mismatch", {item["code"] for item in result["blockers"]})

    def test_fast_ci_without_direct_security_suite_is_blocked(self) -> None:
        result = self._validate_mutated("ci.yml", SECURITY_STEP, SECURITY_STEP.replace(" -t . -v", " -v"))

        self.assert_blocked(result, "security-suite-not-directly-run", job="unit-and-security-fast")

    def test_fast_ci_without_canonical_runner_is_blocked(self) -> None:
        result = self._validate_mutated("ci.yml", "--start tests --top . --pattern 'test*.py'", "--start tests")

        self.assert_blocked(result, "canonical-test-top-level-missing", job="unit-and-security-fast")

    def test_fast_ci_without_static_quality_runner_is_blocked(self) -> None:
        result = self._validate_mutated("ci.yml", "--test-top-level .", "--test-top-level tests")

        self.assert_blocked(result, "canonical-test-top-level-missing", job="lint-and-types")

    def test_fast_ci_without_quality_evidence_validation_is_blocked(self) -> None:
        result = self._validate_mutated(
            "ci.yml", "tools/release/validate_python_quality.py", "tools/release/skip_python_quality.py"
        )

        self.assert_blocked(result, "quality-evidence-not-validated", job="lint-and-types")

    def test_fast_ci_with_conditional_fast_job_is_blocked(self) -> None:
        # Commands stay intact; only the job-level condition disables the job. YAML accepts a quoted key as if.
        disabled = ("    if: ${{ false }}\n", '    "if": ${{ false }}\n', "    'if': ${{ false }}\n")
        for job in ("lint-and-types", "unit-and-security-fast", "wheel-build-smoke", "macos-smoke"):
            for condition in disabled:
                with self.subTest(job=job, condition=condition):
                    result = self._validate_mutated("ci.yml", f"  {job}:\n", f"  {job}:\n" + condition, job=job)

                    self.assert_blocked(result, "fast-ci-job-conditional", job=job)

    def test_fast_ci_with_conditional_step_is_allowed(self) -> None:
        # A step-level ``if:`` at eight spaces only guards one command; the job itself still runs.
        result = self._validate_mutated(
            "ci.yml",
            "      - name: Run stdlib tests\n",
            "      - name: Run stdlib tests\n        if: always()\n",
            job="unit-and-security-fast",
        )

        self.assertNotIn("fast-ci-job-conditional", {item["code"] for item in result["blockers"]})

    def test_fast_ci_with_escaped_job_key_is_blocked(self) -> None:
        # A double-quoted escape spells ``if`` without the two letters meeting anywhere in the source text.
        escaped = '    "i\\u0066": ${{ false }}\n'
        for job in FAST_CI_JOBS:
            with self.subTest(job=job):
                result = self._validate_mutated("ci.yml", f"  {job}:\n", f"  {job}:\n" + escaped, job=job)

                matches = self.assert_blocked(result, "fast-ci-unexpected-key", job=job)
                self.assertTrue(all(isinstance(item["line"], int) for item in matches), matches)

    def test_fast_ci_with_quoted_job_key_is_blocked(self) -> None:
        for quoted in ('    "if": ${{ false }}\n', "    'if': ${{ false }}\n"):
            with self.subTest(key=quoted):
                result = self._validate_mutated(
                    "ci.yml", "  wheel-build-smoke:\n", "  wheel-build-smoke:\n" + quoted, job="wheel-build-smoke"
                )

                matches = self.assert_blocked(result, "fast-ci-unexpected-key", job="wheel-build-smoke")
                self.assertIn("if", {item["text"].partition(":")[0].strip("\"'") for item in matches}, matches)

    def test_fast_ci_with_unknown_plain_key_is_blocked(self) -> None:
        # Unknown plain keys fail the same allow-list at job and step level.
        for job, old, new in (
            ("lint-and-types", "    timeout-minutes: 20\n", "    timeout-minutes: 20\n    retries: 3\n"),
            (
                "unit-and-security-fast",
                "      - name: Run security tests directly\n",
                "      - name: Run security tests directly\n        result: always\n",
            ),
        ):
            with self.subTest(job=job):
                result = self._validate_mutated("ci.yml", old, new, job=job)

                self.assert_blocked(result, "fast-ci-unexpected-key", job=job)

    def test_fast_ci_where_only_a_step_name_mentions_static_only_is_blocked(self) -> None:
        # The flag left the runner command for the next step's name: no run block passes it on any more.
        result = self._validate_mutated(
            "ci.yml",
            "          --static-only\n      - name: Show failed quality command diagnostics\n",
            "      - name: Show failed quality command diagnostics --static-only\n",
            job="lint-and-types",
        )

        self.assert_blocked(result, "fast-ci-static-only-missing", job="lint-and-types")

    def test_fast_ci_where_only_a_with_or_env_value_mentions_a_marker_is_blocked(self) -> None:
        run_block = "        run: >-\n          " + SECURITY_STEP + "\n"
        for wrapper in ("        with:\n          command: ", "        env:\n          COMMAND: "):
            with self.subTest(wrapper=wrapper):
                result = self._validate_mutated(
                    "ci.yml", run_block, wrapper + SECURITY_STEP + "\n", job="unit-and-security-fast"
                )

                self.assert_blocked(result, "security-suite-not-directly-run", job="unit-and-security-fast")

    def test_fast_ci_with_ineffective_required_step_is_blocked(self) -> None:
        # The run block still carries its marker; only the step's own condition or continue-on-error gives it away.
        for job, old, new, step in (
            (
                "unit-and-security-fast",
                "      - name: Run security tests directly\n",
                "      - name: Run security tests directly\n        if: ${{ false }}\n",
                "Run security tests directly",
            ),
            (
                "unit-and-security-fast",
                "      - name: Run security tests directly\n        run: >-\n",
                "      - if: ${{ 1 == 2 }}\n        name: Run security tests directly\n        run: >-\n",
                "Run security tests directly",
            ),
            (
                "unit-and-security-fast",
                "        id: stdlib-tests\n",
                "        id: stdlib-tests\n        continue-on-error: true\n",
                "Run stdlib tests",
            ),
            (
                "lint-and-types",
                "      - name: Run static quality evidence\n",
                "      - name: Run static quality evidence\n        if: ${{ always() && false }}\n",
                "Run static quality evidence",
            ),
        ):
            with self.subTest(job=job, step=step, new=new):
                result = self._validate_mutated("ci.yml", old, new, job=job)

                matches = self.assert_blocked(result, "fast-ci-step-ineffective", job=job)
                self.assertIn(step, {item["step"] for item in matches}, matches)

    def test_fast_ci_with_conditional_artifact_step_is_allowed(self) -> None:
        # The upload step reads run state and carries no required command: another such condition stays allowed.
        result = self._validate_mutated(
            "ci.yml",
            "        if: always() && steps.stdlib-tests.outcome != 'skipped'\n",
            "        if: always() && steps.stdlib-tests.conclusion == 'success'\n",
            job="unit-and-security-fast",
        )

        self.assertEqual(result["status"], "PASS", result["blockers"])

    def test_fast_ci_without_static_only_quality_is_blocked(self) -> None:
        result = self._validate_mutated("ci.yml", "--static-only", "--full-coverage")

        self.assert_blocked(result, "fast-ci-static-only-missing", job="lint-and-types")

    def test_fast_ci_where_only_a_comment_mentions_static_only_is_blocked(self) -> None:
        # YAML drops comments and the shell drops ``#`` words: the quality runner never receives --static-only.
        for comment in ("          # --static-only\n", "    # --static-only\n"):
            with self.subTest(comment=comment):
                result = self._validate_mutated("ci.yml", "          --static-only\n", comment, job="lint-and-types")

                self.assert_blocked(result, "fast-ci-static-only-missing", job="lint-and-types")

    def test_fast_ci_with_qualified_coverage_is_blocked(self) -> None:
        result = self._validate_mutated("ci.yml", "--static-only", "--static-only --qualified-coverage")

        self.assert_blocked(result, "fast-quality-uses-reuse-proof", job="lint-and-types")

    def test_fast_ci_without_packaging_smoke_is_blocked(self) -> None:
        result = self._validate_mutated(
            "ci.yml", "tests/package/run_packaging_smoke.py", "tests/package/skip_packaging_smoke.py"
        )

        self.assert_blocked(result, "packaging-smoke-missing", job="wheel-build-smoke")

    def test_fast_ci_with_qualification_script_is_blocked(self) -> None:
        result = self._validate_mutated("ci.yml", TIMING_UPLOAD_STEP, QUALIFICATION_STEP + TIMING_UPLOAD_STEP)

        self.assert_blocked(result, "pr-workflow-uses-qualification-script")

    def test_matrix_without_canonical_test_runner_is_blocked(self) -> None:
        result = self._validate_mutated(
            "matrix.yml", "--start tests --top . --pattern 'test*.py'", "--start tests", job="test"
        )

        self.assert_blocked(result, "canonical-test-top-level-missing", path="matrix.yml", job="test")

    def test_matrix_without_canonical_foundation_runner_is_blocked(self) -> None:
        result = self._validate_mutated("matrix.yml", "--pattern 'test_*.py'", "--pattern 'test*.py'", job="foundation")

        self.assert_blocked(result, "canonical-test-top-level-missing", path="matrix.yml", job="foundation")

    def test_matrix_without_canonical_quality_runner_is_blocked(self) -> None:
        result = self._validate_mutated("matrix.yml", "--test-top-level .", "--test-top-level tests", job="quality")

        self.assert_blocked(result, "canonical-test-top-level-missing", path="matrix.yml", job="quality")

    def test_matrix_without_direct_security_suite_is_blocked(self) -> None:
        result = self._validate_mutated(
            "matrix.yml", SECURITY_STEP, SECURITY_STEP.replace(" -t . -v", " -v"), job="test"
        )

        self.assert_blocked(result, "security-suite-not-directly-run", path="matrix.yml", job="test")

    def test_matrix_with_qualified_coverage_is_blocked(self) -> None:
        result = self._validate_mutated(
            "matrix.yml",
            "--evidence work/python-quality/run.json",
            "--evidence work/python-quality/run.json --qualified-coverage",
            job="quality",
        )

        self.assert_blocked(result, "full-quality-uses-reuse-proof", path="matrix.yml", job="quality")

    def test_matrix_with_qualification_script_is_blocked(self) -> None:
        result = self._validate_mutated("matrix.yml", TIMING_UPLOAD_STEP, QUALIFICATION_STEP + TIMING_UPLOAD_STEP)

        self.assert_blocked(result, "matrix-workflow-uses-qualification-script", path="matrix.yml")

    def _validate_mutated(self, name: str, old: str, new: str, *, job: str | None = None) -> dict[str, Any]:
        """Validate a copy of the tracked workflows with exactly one text mutation applied."""

        with tempfile.TemporaryDirectory() as tmp:
            workflow_root = Path(tmp) / "workflows"
            shutil.copytree(ROOT / ".github/workflows", workflow_root)
            path = workflow_root / name
            original = path.read_text(encoding="utf-8")
            if job is None:
                mutated = _replaced(original, old, new)
            else:
                match = re.search(rf"(?ms)^  {re.escape(job)}:\n(.*?)(?=^  [\w-]+:\n|\Z)", original)
                self.assertIsNotNone(match, job)
                block = match.group(0)
                mutated = original.replace(block, _replaced(block, old, new), 1)
            path.write_text(mutated, encoding="utf-8")
            return validate_ci_security(workflow_root=workflow_root, tests_root=ROOT / "tests", repository_root=ROOT)

    def assert_blocked(
        self, result: dict[str, Any], code: str, *, path: str = "ci.yml", job: str | None = None
    ) -> list[dict[str, Any]]:
        self.assertEqual(result["status"], "FAIL")
        matches = [item for item in result["blockers"] if item["code"] == code and item["path"] == path]
        self.assertTrue(matches, result["blockers"])
        if job is not None:
            self.assertIn(job, {item.get("job") for item in matches}, result["blockers"])
        return matches


def _replaced(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise AssertionError(f"expected exactly one occurrence of {old!r}")
    return text.replace(old, new)


if __name__ == "__main__":
    unittest.main()
