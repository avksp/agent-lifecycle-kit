from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from tools.ci import qualify_pr_evidence as ci
from tools.release.run_python_quality import _run_command, run_quality
from tools.release.validate_python_quality import validate_quality


class PythonQualityRunnerTests(unittest.TestCase):
    def test_selected_tool_strict_types_cover_supported_platforms(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        policy = json.loads((repository / "policy/python-quality.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as directory:
            for platform in ("win32", "linux", "darwin"):
                with self.subTest(platform=platform):
                    completed = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "mypy",
                            "--strict",
                            "--platform",
                            platform,
                            *policy["tooling"]["paths"],
                            "--cache-dir",
                            str(Path(directory) / platform),
                        ],
                        cwd=repository,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_runner_uses_bounded_command_and_accepts_diagnostic_exit(self) -> None:
        result = _run_command(
            [sys.executable, "-c", "print('diagnostic')"],
            cwd=Path.cwd(),
            timeout_seconds=5,
            output_limit=1024,
            expected_exit_codes={0, 1},
        )

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stdout"].strip(), "diagnostic")
        self.assertFalse(result["timedOut"])
        self.assertFalse(result["outputLimited"])

    def test_runner_rejects_output_over_limit(self) -> None:
        result = _run_command(
            [sys.executable, "-c", "print('x' * 4096)"],
            cwd=Path.cwd(),
            timeout_seconds=5,
            output_limit=128,
            expected_exit_codes={0},
        )

        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(result["outputLimited"])

    def test_output_limit_accepts_below_cap_and_refuses_exact_and_overflow(self) -> None:
        for size, limited in ((3000, False), (4096, True), (4097, True)):
            with self.subTest(output_bytes=size):
                result = _run_command(
                    [sys.executable, "-c", f"import sys; sys.stdout.buffer.write(b'x' * {size})"],
                    cwd=Path.cwd(),
                    timeout_seconds=5,
                    output_limit=4096,
                    expected_exit_codes={0},
                )
                self.assertEqual(result["status"], "FAIL" if limited else "PASS")
                self.assertEqual(result["outputLimited"], limited)
                self.assertEqual(len(result["stdout"].encode()), min(size, 4096))
                if not limited:
                    self.assertEqual(result["returncode"], 0)

    def test_runner_reports_invocation_failure_as_structured_result(self) -> None:
        result = _run_command(
            ["/path/that/does/not/exist"],
            cwd=Path.cwd(),
            timeout_seconds=5,
            output_limit=1024,
            expected_exit_codes={0},
        )

        self.assertEqual(result["status"], "FAIL")
        self.assertIsNone(result["returncode"])
        self.assertTrue(result["stderr"].strip())

    def test_failed_current_coverage_is_retained_and_next_run_cannot_reuse_it(self) -> None:
        policy = json.loads(
            (Path(__file__).resolve().parents[2] / "policy/python-quality.json").read_text(encoding="utf-8")
        )
        policy["limits"]["maxWallSeconds"] = 30
        policy["limits"]["maxOutputBytes"] = 65536
        policy.pop("tooling")
        policy.pop("tests")
        policy["revision"] = 6
        policy["mypy"]["strictClean"] = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "src/agent_lifecycle"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "example.py").write_text("value = 1\n", encoding="utf-8")
            tests = root / "tests"
            tests.mkdir()
            (tests / "__init__.py").write_text("", encoding="utf-8")
            test = tests / "test_case.py"
            test_source = (
                "import unittest\nfrom agent_lifecycle.example import value\n"
                "class Sample(unittest.TestCase):\n"
                "    def test_value(self):\n        self.assertEqual(value, {expected})\n"
            )
            test.write_text(test_source.format(expected=2), encoding="utf-8")
            policy_path = root / "policy.json"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            arguments = dict(
                repository_root=root,
                policy_path=policy_path,
                package_root=package,
                tests_root=tests,
                test_top_level=root,
                base_sha="",
                work_root=root / "work",
            )
            with patch.dict(os.environ, {"PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1"}):
                failed = run_quality(**arguments)
                self.assertEqual(failed["status"], "FAIL")
                coverage = next(row for row in failed["commands"] if row["id"] == "coverage")
                self.assertEqual(coverage["returncode"], 1)
                self.assertFalse(coverage["timedOut"])
                exported = root / failed["artifacts"]["coverage"]
                self.assertGreater(json.loads(exported.read_text(encoding="utf-8"))["totals"]["num_statements"], 0)
                self.assertTrue((root / failed["artifacts"]["coverageData"]).is_file())
                prior = {
                    name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                    for name in failed["artifacts"].values()
                }
                test.write_text(test_source.format(expected=1), encoding="utf-8")
                current = run_quality(**arguments)
            self.assertEqual(current["status"], "PASS", current["blockers"])
            self.assertNotEqual(current["runDirectory"], failed["runDirectory"])
            self.assertNotEqual(current["artifacts"]["coverageData"], failed["artifacts"]["coverageData"])
            self.assertTrue(
                all(hashlib.sha256((root / name).read_bytes()).hexdigest() == digest for name, digest in prior.items())
            )
            format_command = next(row for row in current["commands"] if row["id"] == "ruff-format")
            self.assertEqual(format_command["argv"][-2:], ["--output-format", "json"])

    def test_qualified_runner_invokes_static_tools_and_never_starts_coverage_suite(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        policy = json.loads((repository / "policy/python-quality.json").read_bytes())
        policy.pop("tooling")
        policy.pop("tests")
        policy["mypy"]["strictClean"] = []
        policy["coverage"] = {"minimumStatementLinePercent": 76, "baseline": {}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = root / "src/agent_lifecycle"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("value = 1\n", encoding="utf-8")
            tests = root / "tests"
            tests.mkdir()
            (tests / "__init__.py").write_text("", encoding="utf-8")
            (tests / "test_refuse_run.py").write_text("raise RuntimeError('suite started')\n", encoding="utf-8")
            policy_file = root / "policy.json"
            policy_file.write_text(json.dumps(policy), encoding="utf-8")
            raw = b'{"totals":{"percent_covered":92.0}}'
            binding = {"main": {"sha": "a" * 40}, "coverageSha256": ci.sha256(raw)}
            qualified = ci.QualityInputs(root / "index.json", "b" * 64, "cell", root / "coverage.json")
            with patch.object(ci, "qualification_binding", return_value=(raw, binding)):
                run = run_quality(
                    repository_root=root,
                    policy_path=policy_file,
                    package_root=package,
                    tests_root=tests,
                    test_top_level=root,
                    base_sha="a" * 40,
                    work_root=root / "work",
                    qualified=qualified,
                )
            self.assertEqual(run["status"], "PASS", run["blockers"])
            self.assertEqual(run["qualifiedCoverage"], binding)
            actual = {row["id"] for row in run["commands"]}
            self.assertTrue({"ruff-correctness", "ruff-migration", "ruff-format", "mypy", "coverage-version"} <= actual)
            self.assertTrue({"coverage", "coverage-json"}.isdisjoint(actual))
            self.assertEqual((root / run["artifacts"]["coverage"]).read_bytes(), raw)
            self.assertNotIn("coverageData", run["artifacts"])
            self.assertFalse(list((root / run["runDirectory"]).glob("coverage.data*")))
            self.assertFalse((root / run["runDirectory"] / "test-timings.json").exists())

    def test_static_only_runner_skips_coverage_and_records_static_receipt(self) -> None:
        policy = json.loads((Path(__file__).resolve().parents[2] / "policy/python-quality.json").read_bytes())
        policy.pop("tooling")
        policy.pop("tests")
        policy["revision"] = 6
        policy["mypy"]["strictClean"] = []
        policy["coverage"] = {"minimumStatementLinePercent": 76, "baseline": {}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = root / "src/agent_lifecycle"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("value = 1\n", encoding="utf-8")
            tests = root / "tests"
            tests.mkdir()
            (tests / "__init__.py").write_text("", encoding="utf-8")
            (tests / "test_refuse_run.py").write_text("raise RuntimeError('suite started')\n", encoding="utf-8")
            policy_file = root / "policy.json"
            policy_file.write_text(json.dumps(policy), encoding="utf-8")
            arguments = dict(
                repository_root=root,
                policy_path=policy_file,
                package_root=package,
                tests_root=tests,
                test_top_level=root,
                base_sha="",
                work_root=root / "work",
            )
            with (
                patch("tools.release.run_python_quality._fresh_coverage") as fresh_coverage,
                patch("tools.release.validate_python_quality._validate_coverage") as validate_coverage,
            ):
                run = run_quality(**arguments, static_only=True)

            self.assertEqual(run["status"], "PASS", run["blockers"])
            self.assertIs(True, run["staticOnly"])
            self.assertIsNone(run["artifacts"]["coverage"])
            self.assertNotIn("coverageData", run["artifacts"])
            self.assertNotIn("qualifiedCoverage", run)
            fresh_coverage.assert_not_called()
            validate_coverage.assert_not_called()
            actual = {row["id"] for row in run["commands"]}
            self.assertTrue(
                {
                    "ruff-version",
                    "ruff-correctness",
                    "ruff-migration",
                    "ruff-format",
                    "ruff-line-length",
                    "mypy-version",
                    "mypy",
                }
                <= actual
            )
            self.assertTrue({"coverage", "coverage-json"}.isdisjoint(actual))
            self.assertTrue(all(row["status"] == "PASS" for row in run["commands"]), run["commands"])
            invocation = root / run["runDirectory"]
            self.assertFalse((invocation / "coverage.json").exists())
            self.assertFalse(list(invocation.glob("coverage.data*")))
            self.assertFalse((invocation / "test-timings.json").exists())
            # The receipt is accepted as static-only evidence with no coverage metrics.
            run_path = root / "run.json"
            run_path.write_text(json.dumps(run), encoding="utf-8")
            checked = validate_quality(
                repository_root=root, policy_path=policy_file, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertEqual(checked["status"], "PASS", checked["blockers"])
            self.assertIs(True, checked["staticOnly"])
            self.assertEqual({}, checked["summary"]["coverage"])

    def test_static_only_refuses_qualified_coverage_inputs_before_any_tool_runs(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            work_root = root / "work"
            qualified = ci.QualityInputs(root / "index.json", "b" * 64, "cell", root / "coverage.json")
            with self.assertRaises(ci.ProofError):
                run_quality(
                    repository_root=root,
                    policy_path=root / "policy.json",
                    package_root=root / "src",
                    tests_root=root / "tests",
                    test_top_level=root,
                    base_sha="",
                    work_root=work_root,
                    qualified=qualified,
                    static_only=True,
                )
            self.assertFalse(work_root.exists())
            completed = subprocess.run(
                [
                    sys.executable,
                    str(repository / "tools/release/run_python_quality.py"),
                    "--policy",
                    str(repository / "policy/python-quality.json"),
                    "--package-root",
                    "src/agent_lifecycle",
                    "--tests-root",
                    "tests",
                    "--test-top-level",
                    ".",
                    "--base-sha",
                    "",
                    "--work-root",
                    str(work_root),
                    "--evidence",
                    str(root / "run.json"),
                    "--static-only",
                    "--qualified-proof-index",
                    str(qualified.index),
                    "--qualified-proof-sha256",
                    qualified.digest,
                    "--qualified-proof-cell",
                    qualified.cell,
                    "--qualified-coverage",
                    str(qualified.coverage),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(completed.returncode, 1, completed.stderr)
            self.assertIn("--static-only cannot be combined with qualified coverage inputs", completed.stderr)
            self.assertEqual(completed.stdout.strip(), "")
            self.assertFalse(work_root.exists(), "the refusal must precede any tool or work directory")
            self.assertFalse((root / "run.json").exists())

    def test_selected_tool_gate_rejects_real_lint_type_format_and_source_drift(self) -> None:
        repository = Path(__file__).resolve().parents[2]
        policy = json.loads((repository / "policy/python-quality.json").read_text(encoding="utf-8"))
        # A tiny runtime isolates the selected tool gate. Production floors and
        # runtime baselines are untouched; these fixture sources have no debt.
        for name in ("correctnessBaseline", "migrationBaseline", "formatBaseline", "lineLengthBaseline"):
            policy["ruff"][name] = []
        policy["mypy"]["strictClean"] = ["src/agent_lifecycle/__init__.py"]
        policy["tests"]["paths"] = ["tests/test_case.py"]
        policy["coverage"] = {"minimumStatementLinePercent": 76, "baseline": {}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for relative in (
                *policy["tooling"]["paths"],
                "tools/ci/qualify_pr_evidence.py",
                "tools/release/run_python_quality.py",
                "tools/release/release_common.py",
                "pyproject.toml",
            ):
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(repository / relative, target)
            package = root / "src/agent_lifecycle"
            package.mkdir(parents=True)
            # Real CLIs use the canonical writer outside the tiny checked runtime.
            (package / "__init__.py").write_text(
                "__path__.append(\n    " + repr(str(repository)) + "\n    '/src/agent_lifecycle'\n)\nvalue = 1\n",
                encoding="utf-8",
            )
            subprocess.run(
                [sys.executable, "-m", "ruff", "format", str(package / "__init__.py")],
                capture_output=True,
                check=True,
                timeout=15,
            )
            tests = root / "tests"
            tests.mkdir()
            (tests / "__init__.py").write_text("", encoding="utf-8")
            (tests / "test_case.py").write_text(
                "import unittest\nfrom agent_lifecycle import value\n"
                "class Example(unittest.TestCase):\n"
                "    def test_value(self):\n        self.assertEqual(value, 1)\n",
                encoding="utf-8",
            )
            policy_path, run_path = root / "policy.json", root / "run.json"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")

            def execute(package_argument: str | None = None) -> tuple[dict, dict]:
                with patch.dict(os.environ, {"PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1"}):
                    completed = subprocess.run(
                        [
                            sys.executable,
                            str(repository / "tools/release/run_python_quality.py"),
                            "--policy",
                            "policy.json",
                            "--package-root",
                            package_argument or str(package),
                            "--tests-root",
                            "tests",
                            "--test-top-level",
                            ".",
                            "--base-sha",
                            "",
                            "--work-root",
                            "work",
                            "--evidence",
                            "run.json",
                        ],
                        cwd=root,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    self.assertTrue(completed.stdout.strip(), completed.stderr)
                    run = json.loads(completed.stdout)
                    self.assertEqual(completed.returncode, 0 if run["status"] == "PASS" else 1, completed.stderr)
                    completed = subprocess.run(
                        [
                            sys.executable,
                            str(repository / "tools/release/validate_python_quality.py"),
                            "--policy",
                            "policy.json",
                            "--run-receipt",
                            "run.json",
                            "--work-root",
                            "work",
                            "--evidence",
                            "validation.json",
                        ],
                        cwd=root,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    self.assertTrue(completed.stdout.strip(), completed.stderr)
                    checked = json.loads(completed.stdout)
                    self.assertEqual(completed.returncode, 0 if checked["status"] == "PASS" else 1, completed.stderr)
                return run, checked

            control, checked = execute()
            self.assertEqual(checked["status"], "PASS", checked["blockers"])
            print(
                json.dumps(
                    {
                        "case": "selected-tool-unchanged-control",
                        "status": checked["status"],
                        "sourceInventory": control["sourceInventory"],
                        "commands": control["commands"],
                    }
                )
            )
            relative, checked = execute("src/agent_lifecycle")
            print(
                json.dumps(
                    {
                        "case": "relative-cli-control",
                        "status": checked["status"],
                        "blockers": checked["blockers"],
                        "commands": relative["commands"],
                    }
                )
            )
            self.assertEqual(checked["status"], "PASS", checked["blockers"])
            self.assertEqual(relative["sourceInventory"], control["sourceInventory"])
            self._assert_selected_test_gate(root, policy_path, run_path, control, execute)
            for selected in policy["tooling"]["paths"]:
                self.assertIn(selected, control["sourceInventory"])
                for identifier in ("ruff-correctness", "ruff-migration", "ruff-format", "mypy-strict"):
                    command = next(row for row in control["commands"] if row["id"] == identifier)
                    self.assertIn(selected, command["argv"])
            selected = root / policy["tooling"]["paths"][0]
            original = selected.read_bytes()
            seeds = {
                "lint": ("\n\nunused_import_probe = undefined_quality_probe\n", "new-quality-finding"),
                "type": ('\n\ntyped_quality_probe: int = "wrong"\n', "quality-strict-command-failed"),
                "format": ("\n\nformat_quality_probe=[1,2,3]\n", "new-quality-finding"),
            }
            for label, (seed, expected) in seeds.items():
                with self.subTest(seed=label):
                    selected.write_bytes(original + seed.encode("utf-8"))
                    run, checked = execute()
                    self.assertEqual(checked["status"], "FAIL", checked)
                    self.assertIn(expected, {row["code"] for row in checked["blockers"]})
                    print(
                        json.dumps(
                            {
                                "case": label,
                                "status": checked["status"],
                                "blockers": checked["blockers"],
                                "commands": run["commands"],
                            }
                        )
                    )
                    selected.write_bytes(original)
            # Reuse real passing outputs, then change otherwise clean source.
            run_path.write_text(json.dumps(control), encoding="utf-8")
            selected.write_bytes(original + b"\n# clean source changed after the run\n")
            checked = validate_quality(
                repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertEqual(checked["status"], "FAIL")
            self.assertIn("quality-source-inventory-drift", {row["code"] for row in checked["blockers"]})
            print(json.dumps({"case": "source-drift", "status": checked["status"], "blockers": checked["blockers"]}))
            selected.write_bytes(original)
            checked = validate_quality(
                repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertEqual(checked["status"], "PASS", checked["blockers"])
            # An omitted selected argv cannot reuse the same successful results.
            command = next(row for row in control["commands"] if row["id"] == "ruff-correctness")
            command["argv"].remove(policy["tooling"]["paths"][0])
            run_path.write_text(json.dumps(control), encoding="utf-8")
            checked = validate_quality(
                repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertIn("quality-command-scope-mismatch", {row["code"] for row in checked["blockers"]})

    def _assert_selected_test_gate(
        self,
        root: Path,
        policy_path: Path,
        run_path: Path,
        control: dict,
        execute: Callable[[], tuple[dict, dict]],
    ) -> None:
        selected = root / "tests/test_case.py"
        original = selected.read_bytes()
        original_policy = policy_path.read_bytes()
        self.assertIn("tests/test_case.py", control["sourceInventory"])
        try:
            seed = b"\n\ndef quality_scope_probe():\n    return undefined_quality_test_probe\n"
            selected.write_bytes(original + seed)
            run, checked = execute()
            self.assertIn("new-quality-finding", {row["code"] for row in checked["blockers"]})
            findings = json.loads((root / run["artifacts"]["ruffCorrectness"]).read_text())
            self.assertTrue(any(row["code"] == "F821" and row["filename"] == str(selected) for row in findings))
            # With F removed, real Ruff misses the seed. The policy floor must
            # still refuse the otherwise passing run, independently of Ruff.
            weakened = json.loads(original_policy)
            weakened["ruff"]["correctnessSelectors"].remove("F")
            policy_path.write_text(json.dumps(weakened), encoding="utf-8")
            run, checked = execute()
            self.assertEqual(run["status"], "PASS", run["blockers"])
            self.assertEqual(json.loads((root / run["artifacts"]["ruffCorrectness"]).read_text()), [])
            self.assertIn("quality-correctness-selectors-invalid", {row["code"] for row in checked["blockers"]})
            policy_path.write_bytes(original_policy)
            selected.write_bytes(original + b"\n# changed clean test source\n")
            run_path.write_text(json.dumps(control), encoding="utf-8")
            checked = validate_quality(
                repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertIn("quality-source-inventory-drift", {row["code"] for row in checked["blockers"]})
            selected.write_bytes(original)
            omitted = copy.deepcopy(control)
            command = next(row for row in omitted["commands"] if row["id"] == "ruff-correctness")
            command["argv"].remove("tests/test_case.py")
            run_path.write_text(json.dumps(omitted), encoding="utf-8")
            checked = validate_quality(
                repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertIn("quality-command-scope-mismatch", {row["code"] for row in checked["blockers"]})
            print(json.dumps({"case": "selected-test-real-lint-floor-source-argv", "status": "PASS"}))
        finally:
            selected.write_bytes(original)
            policy_path.write_bytes(original_policy)


if __name__ == "__main__":
    unittest.main()
