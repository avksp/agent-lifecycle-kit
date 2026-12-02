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

from validate_ci_security import validate_ci_security  # noqa: E402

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
        # Commands stay intact; only the job-level condition disables the job.
        disabled = "    if: ${{ false }}\n"
        for job in ("lint-and-types", "unit-and-security-fast", "wheel-build-smoke", "macos-smoke"):
            with self.subTest(job=job):
                result = self._validate_mutated("ci.yml", f"  {job}:\n", f"  {job}:\n" + disabled, job=job)

                self.assert_blocked(result, "fast-ci-job-conditional", job=job)

    def test_fast_ci_without_static_only_quality_is_blocked(self) -> None:
        result = self._validate_mutated("ci.yml", "--static-only", "--full-coverage")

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
    ) -> None:
        self.assertEqual(result["status"], "FAIL")
        matches = [item for item in result["blockers"] if item["code"] == code and item["path"] == path]
        self.assertTrue(matches, result["blockers"])
        if job is not None:
            self.assertIn(job, {item.get("job") for item in matches}, result["blockers"])


def _replaced(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise AssertionError(f"expected exactly one occurrence of {old!r}")
    return text.replace(old, new)


if __name__ == "__main__":
    unittest.main()
