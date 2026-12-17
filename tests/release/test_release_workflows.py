from __future__ import annotations

import itertools
import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.ci.qualify_pr_evidence import PLATFORMS, PYTHONS

ROOT = Path(__file__).resolve().parents[2]
CI = ".github/workflows/ci.yml"
MATRIX = ".github/workflows/matrix.yml"
ACTION_USE_RE = re.compile(r"^\s*(?:-\s+)?uses:\s+[^@\s]+@([0-9a-f]{40})\s+#.*\bv\d")
# The same markers tools/release/validate_ci_security.py enforces, pinned here independently.
FAST_CI_RUNNER_MARKER = "tools/ci/run_unittest.py --start tests --top . --pattern 'test*.py'"
FOUNDATION_RUNNER_MARKER = "tools/ci/run_unittest.py --start tests --top . --pattern 'test_*.py'"
SECURITY_SUITE_MARKER = "-m unittest discover -s tests/security -t . -v"
STATIC_QUALITY_MARKER = (
    "tools/release/run_python_quality.py --policy policy/python-quality.json "
    "--package-root src/agent_lifecycle --tests-root tests --test-top-level ."
)
PACKAGING_SMOKE_MARKER = "tests/package/run_packaging_smoke.py"
QUALIFICATION_SCRIPT = "qualify_pr_evidence"


class ReleaseWorkflowTests(unittest.TestCase):
    def test_test_matrices_include_python_3_14(self) -> None:
        for relative_path in [CI, MATRIX]:
            workflow = (ROOT / relative_path).read_text(encoding="utf-8")
            self.assertIn('"3.14"', workflow, relative_path)
        matrix = (ROOT / MATRIX).read_text(encoding="utf-8")
        for job in ("test", "foundation", "quality"):
            self.assertIn('"3.14"', _job_block(matrix, job), job)

    def test_complete_supported_runtime_and_quality_matrices(self) -> None:
        versions = list(PYTHONS)
        platforms = list(PLATFORMS)
        matrix = (ROOT / MATRIX).read_text(encoding="utf-8")
        ci = (ROOT / CI).read_text(encoding="utf-8")
        for name, block in {
            "platform": _job_block(matrix, "test"),
            "manual": _job_block(matrix, "contract"),
            "quality": _job_block(matrix, "quality"),
            "foundation": _job_block(matrix, "foundation"),
        }.items():
            key = "python-version" if name == "foundation" else "python"
            axes = _matrix_axes(block)
            self.assertEqual(set(axes), {key} | ({"os"} if name in ("platform", "manual") else set()), name)
            self.assertEqual(axes[key], versions, name)
            self.assertNotIn("continue-on-error", block, name)
            self.assertNotIn("exclude:", block, name)
            self.assertNotIn("include:", block, name)
            if name in ("platform", "manual"):
                self.assertEqual(axes["os"], platforms, name)
                self.assertEqual(
                    set(itertools.product(axes["os"], axes[key])), set(itertools.product(platforms, versions)), name
                )
        for forbidden in ("continue-on-error", "exclude:", "include:"):
            self.assertNotIn(forbidden, matrix)
        # PR-0.2a replaced the decide/probe/control gating: the full matrix runs nightly, on release
        # tags and on dispatch, and neither workflow consults the PR qualification script any more.
        self.assertEqual(_trigger_names(matrix), ["schedule", "push", "workflow_dispatch"])
        self.assertRegex(_triggers(matrix), r'(?m)^    - cron: "[^"]+"\n')
        self.assertRegex(_triggers(matrix), r"(?m)^    tags: \[[^\]]+\]\n")
        for relative_path, workflow in ((MATRIX, matrix), (CI, ci)):
            self.assertNotIn(QUALIFICATION_SCRIPT, workflow, relative_path)

    def test_matrix_checks_continue_after_blank_lines_and_comments(self) -> None:
        matrix = (ROOT / MATRIX).read_text(encoding="utf-8")
        ci = (ROOT / CI).read_text(encoding="utf-8")
        for job, separator in itertools.product(
            ("test", "foundation", "quality"),
            ("\n", "        # matrix annotation\n", "\n# annotation\n"),
        ):
            block = _job_block(matrix, job)
            key = "python-version" if job == "foundation" else "python"
            axis = f"        {key}: " + json.dumps(list(PYTHONS)) + "\n"
            self.assertIn(axis, block)
            with self.subTest(job=job, separator=separator):
                annotated = block.replace(axis, axis + separator, 1)
                with patch.object(Path, "read_text", side_effect=[matrix.replace(block, annotated, 1), ci]):
                    self.test_complete_supported_runtime_and_quality_matrices()
                exclusion = f'        exclude:\n          - {key}: "3.11"\n'
                changed = block.replace(axis, axis + separator + exclusion, 1)
                with (
                    patch.object(Path, "read_text", side_effect=[matrix.replace(block, changed, 1), ci]),
                    self.assertRaisesRegex(AssertionError, "exclude"),
                ):
                    self.test_complete_supported_runtime_and_quality_matrices()

    def test_fast_ci_jobs_and_triggers_replace_the_qualification_graph(self) -> None:
        ci = (ROOT / CI).read_text(encoding="utf-8")
        self.assertEqual(_trigger_names(ci), ["pull_request", "push", "workflow_dispatch"])
        self.assertIn("  push:\n    branches: [main]\n", _triggers(ci))
        self.assertEqual(
            re.findall(r"(?m)^  ([a-z][a-z-]*):$", ci.split("\njobs:\n", 1)[1]),
            ["lint-and-types", "unit-and-security-fast", "wheel-build-smoke", "macos-smoke"],
        )
        unit = " ".join(_job_block(ci, "unit-and-security-fast").split())
        self.assertIn(FAST_CI_RUNNER_MARKER, unit)
        self.assertIn(SECURITY_SUITE_MARKER, unit)
        lint = " ".join(_job_block(ci, "lint-and-types").split())
        self.assertIn(STATIC_QUALITY_MARKER, lint)
        self.assertIn("--static-only", lint)
        self.assertIn("tools/release/validate_python_quality.py", lint)
        self.assertNotIn("--qualified-coverage", lint)
        self.assertIn(PACKAGING_SMOKE_MARKER, " ".join(_job_block(ci, "wheel-build-smoke").split()))
        self.assertIn("    name: macos-latest / smoke\n", _job_block(ci, "macos-smoke"))
        self.assertIn(
            "    runs-on: ${{ github.event_name == 'workflow_dispatch' && 'macos-latest' || 'macos-26-intel' }}\n",
            _job_block(ci, "macos-smoke"),
        )
        self.assertNotIn("continue-on-error", ci)
        self.assertNotIn(QUALIFICATION_SCRIPT, ci)

    def test_each_full_family_keeps_its_own_discovery(self) -> None:
        workflow = (ROOT / MATRIX).read_text(encoding="utf-8")
        platform = " ".join(_job_block(workflow, "test").split())
        foundation = " ".join(_job_block(workflow, "foundation").split())
        quality = " ".join(_job_block(workflow, "quality").split())
        self.assertIn(FAST_CI_RUNNER_MARKER, platform)
        self.assertIn(SECURITY_SUITE_MARKER, platform)
        self.assertIn(FOUNDATION_RUNNER_MARKER, foundation)
        self.assertIn("tools/release/run_python_quality.py", quality)
        self.assertIn("--tests-root tests --test-top-level .", quality)
        self.assertNotIn("--qualified-coverage", quality)

    def test_reduced_contract_modules_keep_strict_type_guard(self) -> None:
        ci = (ROOT / CI).read_text(encoding="utf-8")
        matrix = (ROOT / MATRIX).read_text(encoding="utf-8")
        # PR-0.2a moved the step verbatim from the PR quality job to lint-and-types; the matrix keeps it.
        for workflow, job in ((ci, "lint-and-types"), (matrix, "quality")):
            step = (
                _job_block(workflow, job)
                .split("- name: Check strict types in reduced contract modules\n", 1)[1]
                .split("\n      - name:", 1)[0]
            )
            self.assertIn('"$CELL_VENV_PYTHON" -m mypy --strict', step)
            for module in ("preparation_policy", "agent_plugin_qualification_schemas"):
                self.assertIn("src/agent_lifecycle/contracts/" + module + ".py", step)
            self.assertNotIn("ignore", step)

    def test_release_and_publication_use_python_3_14_packaging_smoke(self) -> None:
        for relative_path in [
            ".github/workflows/release.yml",
            ".github/workflows/publish.yml",
        ]:
            workflow = (ROOT / relative_path).read_text(encoding="utf-8")
            self.assertIn('python-version: "3.14"', workflow, relative_path)
            self.assertIn("tests/package/run_packaging_smoke.py", workflow, relative_path)
            self.assertIn("--python python", workflow, relative_path)

    def test_ci_and_release_use_tracked_release_neutrality_scope(self) -> None:
        for relative_path in [".github/workflows/ci.yml", ".github/workflows/release.yml"]:
            workflow = (ROOT / relative_path).read_text(encoding="utf-8")
            self.assertIn("neutrality scan --scope tracked-release", workflow, relative_path)
            self.assertNotIn("neutrality scan --scope current-tree-complete", workflow, relative_path)

    def test_all_actions_are_sha_pinned_and_checkout_credentials_are_disabled(self) -> None:
        workflow_paths = sorted((ROOT / ".github/workflows").glob("*.yml"))
        self.assertEqual(
            {path.name for path in workflow_paths},
            {
                "ci-timing-control.yml",
                "ci.yml",
                "codeql.yml",
                "matrix.yml",
                "publish.yml",
                "release.yml",
            },
        )
        for path in workflow_paths:
            lines = path.read_text(encoding="utf-8").splitlines()
            action_lines = [line for line in lines if "uses:" in line]
            self.assertTrue(action_lines, path.name)
            for line in action_lines:
                self.assertRegex(line, ACTION_USE_RE, path.name)
            checkout_indexes = [index for index, line in enumerate(lines) if "uses: actions/checkout@" in line]
            for index in checkout_indexes:
                nearby = "\n".join(lines[index : index + 10])
                self.assertIn("persist-credentials: false", nearby, path.name)

    def test_privileged_publication_validates_tag_ancestry(self) -> None:
        publish = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        self.assertGreaterEqual(publish.count("validate_release_ref.py"), 2)
        self.assertIn("origin/main", publish)

    def test_codeql_and_dependabot_are_declared(self) -> None:
        codeql = (ROOT / ".github/workflows/codeql.yml").read_text(encoding="utf-8")
        dependabot = (ROOT / ".github/dependabot.yml").read_text(encoding="utf-8")
        self.assertIn("github/codeql-action/init@", codeql)
        self.assertIn("github/codeql-action/analyze@", codeql)
        codeql_revisions = re.findall(r"github/codeql-action/(?:init|analyze)@([0-9a-f]{40})", codeql)
        self.assertEqual(len(codeql_revisions), 2)
        self.assertEqual(len(set(codeql_revisions)), 1)
        self.assertIn("package-ecosystem: github-actions", dependabot)
        self.assertIn("github/codeql-action/*", dependabot)
        self.assertIn("package-ecosystem: pip", dependabot)


def _matrix_axes(block: str) -> dict[str, list[str]]:
    """Parse the strategy matrix axes of one job, continuing past blank lines and comments."""

    header = re.search(r"^      matrix:$", block, re.MULTILINE)
    if header is None:
        raise AssertionError("job matrix not found")
    axes = {}
    for line in block[header.end() :].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith("        "):
            break
        axis_match = re.fullmatch(r"        (os|python(?:-version)?): (\[.*\])", line)
        if axis_match is None:
            raise AssertionError(f"unexpected matrix row: {line.strip()}")
        axis, values = axis_match.groups()
        if axis in axes:
            raise AssertionError(f"duplicate matrix axis: {axis}")
        axes[axis] = [value.strip() for value in values[1:-1].split(",")] if axis == "os" else json.loads(values)
    return axes


def _triggers(workflow: str) -> str:
    """Return the top-level ``on:`` block of one workflow."""

    match = re.search(r"(?ms)^on:\n(.*?)(?=^\S|\Z)", workflow)
    if match is None:
        raise AssertionError("workflow triggers not found")
    return match.group(1)


def _trigger_names(workflow: str) -> list[str]:
    return re.findall(r"(?m)^  ([a-z_]+):$", _triggers(workflow))


def _job_block(workflow: str, job_id: str) -> str:
    match = re.search(rf"^  {re.escape(job_id)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", workflow, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"workflow job not found: {job_id}")
    return match.group(1)


if __name__ == "__main__":
    unittest.main()
