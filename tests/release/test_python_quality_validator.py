from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.ci import qualify_pr_evidence as ci
from tools.release.release_common import digest_value
from tools.release.validate_python_quality import _validate_policy, validate_quality


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _policy(source_digest: str) -> dict:
    baseline = [{"path": "src/example.py", "code": "F401", "count": 0, "sourceDigest": source_digest}]
    return {
        "schemaVersion": "agent-python-quality-policy.v1",
        "revision": 1,
        "toolchain": {"ruff": "0.16.3", "mypy": "1.17.1", "coverage": "7.10.6"},
        "ruff": {
            "targetVersion": "py311",
            "lineLength": 120,
            "sourceRoots": ["src"],
            "firstParty": ["agent_lifecycle"],
            "correctnessSelectors": ["E4", "E7", "E9", "F", "B"],
            "migrationSelectors": ["I", "UP", "RUF", "SIM", "PTH", "ARG", "BLE"],
            "intentionalFindings": [],
            "correctnessBaseline": baseline,
            "migrationBaseline": [],
            "formatBaseline": [],
            "lineLengthBaseline": [],
        },
        "mypy": {"strictClean": [], "baseline": []},
        "coverage": {"minimumStatementLinePercent": 76.0, "baseline": {}},
        "limits": {"maxWallSeconds": 900, "maxOutputBytes": 16777216, "maxBaselineEntries": 20000},
        "productionPromotionClaimed": False,
    }


def _run_receipt() -> dict:
    return {
        "schemaVersion": "agent-python-quality-run.v1",
        "status": "PASS",
        "toolchain": {"ruff": "0.16.3", "mypy": "1.17.1", "coverage": "7.10.6"},
        "changedPaths": [],
        "commands": [
            {"id": "ruff-format", "status": "PASS", "returncode": 0, "timedOut": False, "outputLimited": False}
        ],
        "artifacts": {
            "ruffCorrectness": "work/raw/ruff-correctness.stdout.json",
            "ruffMigration": "work/raw/ruff-migration.stdout.json",
            "ruffFormat": "work/raw/ruff-format.stdout.txt",
            "ruffLineLength": "work/raw/ruff-line-length.stdout.json",
            "mypy": "work/raw/mypy.stdout.txt",
            "coverage": "work/raw/coverage.json",
        },
    }


def _static_only_fixture(root: Path) -> tuple[Path, Path, dict]:
    """Clean static-only evidence inside one invocation; no coverage artifact anywhere."""
    source = root / "src/example.py"
    source.parent.mkdir(parents=True)
    source.write_text("value = 1\n", encoding="utf-8")
    invocation = root / "work/run-static"
    invocation.mkdir(parents=True)
    policy_path = root / "policy.json"
    policy_path.write_text(json.dumps(_policy(_digest(source))), encoding="utf-8")
    run = _run_receipt()
    run["runDirectory"] = "work/run-static"
    run["staticOnly"] = True
    for key, original in run["artifacts"].items():
        if key == "coverage":
            run["artifacts"][key] = None
            continue
        path = invocation / Path(original).name
        run["artifacts"][key] = path.relative_to(root).as_posix()
        path.write_text("Success: no issues found\n" if key == "mypy" else "[]", encoding="utf-8")
    return policy_path, root / "run.json", run


class PythonQualityValidatorTests(unittest.TestCase):
    def test_qualified_validation_requires_raw_binding_and_existing_coverage_floor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = root / "src"
            package.mkdir()
            source = package / "example.py"
            source.write_text("value = 1\n", encoding="utf-8")
            policy = root / "policy.json"
            policy.write_text(json.dumps(_policy(_digest(source))), encoding="utf-8")
            work = root / "work"
            invocation = work / "run-qualified"
            invocation.mkdir(parents=True)
            run = _run_receipt()
            run["runDirectory"] = "work/run-qualified"
            for key, original in run["artifacts"].items():
                path = invocation / Path(original).name
                run["artifacts"][key] = path.relative_to(root).as_posix()
                if key != "coverage":
                    path.write_text("" if key == "mypy" else "[]", encoding="utf-8")
            coverage_path = root / run["artifacts"]["coverage"]
            receipt = root / "run.json"
            args = ci.QualityInputs(root / "index.json", "a" * 64, "cell", root / "raw.json")

            def store(raw: bytes) -> dict:
                coverage_path.write_bytes(raw)
                binding = {"main": {"sha": "b" * 40}, "coverageSha256": ci.sha256(raw)}
                run["qualifiedCoverage"] = binding
                run["sourceRevision"] = binding["main"]["sha"]
                run["runDigest"] = digest_value({key: value for key, value in run.items() if key != "runDigest"})
                receipt.write_text(json.dumps(run), encoding="utf-8")
                return binding

            def validate(qualified=None) -> dict:
                return validate_quality(
                    repository_root=root,
                    policy_path=policy,
                    run_receipt_path=receipt,
                    work_root=work,
                    qualified=qualified,
                )

            good = b'{"totals":{"percent_covered":92.0}}'
            binding = store(good)
            self.assertIn("quality-qualified-inputs-required", {row["code"] for row in validate()["blockers"]})
            with mock.patch.object(ci, "qualification_binding", return_value=(good, binding)):
                valid = validate(args)
                self.assertEqual(valid["status"], "PASS", valid["blockers"])
                self.assertEqual(valid["qualifiedCoverage"], binding)
                coverage_path.write_bytes(good + b" ")
                self.assertIn(
                    "quality-qualified-coverage-bytes-differ", {row["code"] for row in validate(args)["blockers"]}
                )
                coverage_path.write_bytes(good)
                database = invocation / "coverage.data"
                database.touch()
                self.assertIn(
                    "quality-qualified-coverage-database-present", {row["code"] for row in validate(args)["blockers"]}
                )
                database.unlink()
            low = b'{"totals":{"percent_covered":75.9}}'
            binding = store(low)
            with mock.patch.object(ci, "qualification_binding", return_value=(low, binding)):
                self.assertIn("coverage-floor-failed", {row["code"] for row in validate(args)["blockers"]})

    def test_selected_test_scope_refuses_invalid_paths_and_baselines(self) -> None:
        path = Path(__file__).resolve().parents[2] / "policy/python-quality.json"
        policy = json.loads(path.read_text())
        self.assertEqual(_validate_policy(policy), [])
        selected = policy["tests"]["paths"][0]
        invalid_scopes = (
            None,
            {},
            {"paths": None},
            {"paths": []},
            {"paths": [selected, selected]},
            {"paths": ["../outside.py"]},
            {"paths": ["/outside.py"]},
            {"paths": ["tests/../outside.py"]},
            {"paths": ["tools/release/example.py"]},
            {"paths": ["tests/*.py"]},
            {"paths": [None]},
        )
        for scope in invalid_scopes:
            with self.subTest(scope=scope):
                invalid = copy.deepcopy(policy)
                invalid["tests"] = scope
                self.assertIn("quality-tests-policy-invalid", {row["code"] for row in _validate_policy(invalid)})
        invalid = copy.deepcopy(policy)
        del invalid["tests"]
        self.assertIn("quality-tests-policy-invalid", {row["code"] for row in _validate_policy(invalid)})
        outside = "tests/release/test_quality_outside_scope.py"
        for section, key in (("tooling", "paths"), ("mypy", "strictClean")):
            invalid = copy.deepcopy(policy)
            invalid[section][key].append(outside)
            self.assertIn("quality-tests-scope-escape", {row["code"] for row in _validate_policy(invalid)})
        names = ("correctnessBaseline", "migrationBaseline", "formatBaseline", "lineLengthBaseline")
        baselines = [("ruff", name) for name in names] + [("mypy", "baseline")]
        disguised = (
            "./" + selected,
            str(Path.cwd() / selected),
            selected.replace("/", "\\"),
            "tests/../" + selected,
        )
        for section, name in baselines:
            for test_path in (selected, outside, *disguised):
                invalid = copy.deepcopy(policy)
                invalid[section][name].append({"path": test_path, "code": "F821", "count": 1, "sourceDigest": "a" * 64})
                self.assertIn("quality-tests-baseline-forbidden", {row["code"] for row in _validate_policy(invalid)})

    def test_current_correctness_selectors_and_historical_scope_interpretation(self) -> None:
        path = Path(__file__).resolve().parents[2] / "policy/python-quality.json"
        policy = json.loads(path.read_text())
        for selectors in (None, [], {}, "F", ["E4", "E7", "E9", "B"]):
            with self.subTest(selectors=selectors):
                invalid = copy.deepcopy(policy)
                invalid["ruff"]["correctnessSelectors"] = selectors
                self.assertIn(
                    "quality-correctness-selectors-invalid", {row["code"] for row in _validate_policy(invalid)}
                )
        for revision in (None, "9", 9.0, True, 0, -1):
            for declared in (True, False):
                with self.subTest(invalid_revision=revision, tests_declared=declared):
                    invalid = copy.deepcopy(policy)
                    invalid["revision"] = revision
                    if not declared:
                        del invalid["tests"]
                    self.assertIn("quality-policy-revision-invalid", {row["code"] for row in _validate_policy(invalid)})
        legacy_opt_in = copy.deepcopy(policy)
        legacy_opt_in["revision"] = 8
        legacy_opt_in["ruff"]["correctnessSelectors"].remove("F")
        self.assertIn("quality-correctness-selectors-invalid", {row["code"] for row in _validate_policy(legacy_opt_in)})
        for revision in (7, 8):
            with self.subTest(historical_revision=revision):
                legacy = copy.deepcopy(policy)
                legacy["revision"] = revision
                del legacy["tests"]
                self.assertEqual(_validate_policy(legacy), [])

    def test_selected_tool_scopes_refuse_invalid_paths_and_runtime_baseline_reuse(self) -> None:
        path = Path(__file__).resolve().parents[2] / "policy/python-quality.json"
        policy = json.loads(path.read_text())
        self.assertEqual(_validate_policy(policy), [])
        for value in (None, {}, {"paths": None}):
            invalid = copy.deepcopy(policy)
            invalid["tooling"] = value
            self.assertIn("quality-tooling-policy-invalid", {row["code"] for row in _validate_policy(invalid)})
        invalid = copy.deepcopy(policy)
        del invalid["tooling"]
        self.assertIn("quality-tooling-policy-invalid", {row["code"] for row in _validate_policy(invalid)})
        for selected in ("../outside.py", "/outside.py", "tools/release/../outside.py", None):
            with self.subTest(path=selected):
                invalid = copy.deepcopy(policy)
                invalid["tooling"]["paths"] = [selected]
                self.assertTrue(_validate_policy(invalid))
        invalid = copy.deepcopy(policy)
        invalid["tooling"]["paths"] *= 2
        self.assertTrue(_validate_policy(invalid))
        for baseline in ("correctnessBaseline", "migrationBaseline", "formatBaseline", "lineLengthBaseline"):
            invalid = copy.deepcopy(policy)
            invalid["ruff"][baseline].append(
                {"path": policy["tooling"]["paths"][0], "code": "F401", "count": 1, "sourceDigest": "a" * 64}
            )
            self.assertIn("quality-tooling-baseline-forbidden", {row["code"] for row in _validate_policy(invalid)})

    def _coverage_result(
        self,
        totals: dict,
        *,
        modern: bool = True,
        cli: bool = False,
        coverage_overrides: dict | None = None,
        files: dict | None = None,
        meta: dict | None = None,
    ) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src/example.py"
            source.parent.mkdir()
            source.write_text("value = 1\n", encoding="utf-8")
            raw = root / "work/raw"
            raw.mkdir(parents=True)
            for name in ("ruff-correctness.stdout.json", "ruff-migration.stdout.json", "ruff-line-length.stdout.json"):
                (raw / name).write_text("[]\n", encoding="utf-8")
            (raw / "ruff-format.stdout.txt").write_text("1 file already formatted\n", encoding="utf-8")
            (raw / "mypy.stdout.txt").write_text("Success: no issues found\n", encoding="utf-8")
            report = {"totals": totals}
            if files is not None:
                report["files"] = files
            report["meta"] = meta if meta is not None else {"format": 3, "version": "7.10.6", "branch_coverage": True}
            (raw / "coverage.json").write_text(json.dumps(report), encoding="utf-8")
            policy = _policy(_digest(source))
            if modern:
                policy["revision"] = 5
                policy["coverage"]["minimumCombinedPercent"] = 76.0
            if coverage_overrides is not None:
                policy["coverage"].update(coverage_overrides)
            policy_path, run_path = root / "policy.json", root / "run.json"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            run_path.write_text(json.dumps(_run_receipt()), encoding="utf-8")
            if not cli:
                return validate_quality(
                    repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
                )
            script = Path(__file__).resolve().parents[2] / "tools/release/validate_python_quality.py"
            output = root / "validation.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--policy",
                    str(policy_path),
                    "--run-receipt",
                    str(run_path),
                    "--work-root",
                    str(root / "work"),
                    "--evidence",
                    str(output),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            value = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(completed.stdout), value)
            self.assertEqual(completed.returncode, 0 if value["status"] == "PASS" else 1)
            return value

    @staticmethod
    def _summary(lines: int, covered: int, branches: int, covered_branches: int) -> dict:
        return {
            "num_statements": lines,
            "covered_lines": covered,
            "missing_lines": lines - covered,
            "num_branches": branches,
            "covered_branches": covered_branches,
            "missing_branches": branches - covered_branches,
            "percent_covered": 100 * (covered + covered_branches) / (lines + branches),
        }

    @staticmethod
    def _extended_floors() -> dict:
        return {
            "minimumBranchPercent": 71,
            "criticalFileFloors": {"src/example.py": {"minimumStatementLinePercent": 85, "minimumBranchPercent": 71}},
        }

    def test_branch_floor_rejects_full_lines_zero_branches_via_cli(self) -> None:
        totals = self._summary(1000, 1000, 100, 0)
        files = {
            "src/example.py": {"summary": self._summary(100, 100, 100, 0)},
            "src/other.py": {"summary": self._summary(900, 900, 0, 0)},
        }
        value = self._coverage_result(totals, cli=True, coverage_overrides=self._extended_floors(), files=files)
        self.assertEqual("FAIL", value["status"])
        self.assertTrue(
            any(
                x.get("code") == "coverage-floor-failed" and x.get("metric") == "branchPercent"
                for x in value["blockers"]
            ),
            value,
        )

    def test_critical_floor_fails_with_passing_global_counts_and_accepts_exact_boundary(self) -> None:
        totals = self._summary(1000, 950, 200, 150)
        files = {
            "src/example.py": {"summary": self._summary(100, 90, 100, 70)},
            "src/other.py": {"summary": self._summary(900, 860, 100, 80)},
        }
        value = self._coverage_result(totals, cli=True, coverage_overrides=self._extended_floors(), files=files)
        self.assertEqual("FAIL", value["status"])
        self.assertEqual(["coverage-critical-floor-failed"], [x["code"] for x in value["blockers"]])
        self.assertEqual("src/example.py", value["blockers"][0]["path"])
        files["src/example.py"]["summary"] = self._summary(100, 84, 100, 90)
        files["src/other.py"]["summary"] = self._summary(900, 866, 100, 60)
        value = self._coverage_result(totals, cli=True, coverage_overrides=self._extended_floors(), files=files)
        self.assertEqual("FAIL", value["status"])
        self.assertEqual(["statementLinePercent"], [x["metric"] for x in value["blockers"]])
        files["src/example.py"]["summary"] = self._summary(100, 85, 100, 71)
        files["src/other.py"]["summary"] = self._summary(900, 865, 100, 79)
        value = self._coverage_result(totals, cli=True, coverage_overrides=self._extended_floors(), files=files)
        self.assertEqual("PASS", value["status"], value)
        self.assertEqual(71.0, value["summary"]["coverage"]["criticalFiles"]["src/example.py"]["branchPercent"])

    def test_extended_artifact_missing_files_versions_and_inconsistent_counts_refuse(self) -> None:
        totals = self._summary(100, 90, 100, 90)
        valid = {"src/example.py": {"summary": totals}}
        cases = [
            None,
            {},
            {"src/example.py": None},
            {"src/example.py": {}},
            {"src/example.py": {"summary": self._summary(100, 89, 100, 90)}},
            {"src/example.py": {"summary": self._summary(100, 90, 0, 0)}},
        ]
        bad = copy.deepcopy(valid)
        bad["src/example.py"]["summary"]["covered_branches"] = float("nan")
        cases.append(bad)
        bad = copy.deepcopy(valid)
        bad["src/example.py"]["summary"].pop("missing_branches")
        cases.append(bad)
        for files in cases:
            with self.subTest(files=str(files)[:60]):
                value = self._coverage_result(totals, coverage_overrides=self._extended_floors(), files=files)
                self.assertEqual("FAIL", value["status"])
                self.assertEqual(["coverage-artifact-invalid"], [x["code"] for x in value["blockers"]])
        for meta in (
            {},
            {"format": 99, "version": "7.10.6", "branch_coverage": True},
            {"format": 3, "version": "unknown", "branch_coverage": True},
            {"format": 3, "version": "7.10.6", "branch_coverage": False},
        ):
            value = self._coverage_result(totals, coverage_overrides=self._extended_floors(), files=valid, meta=meta)
            self.assertEqual("FAIL", value["status"])

    def test_windows_coverage_names_normalize_but_alias_duplicates_refuse(self) -> None:
        totals = self._summary(100, 90, 100, 90)
        files = {"src\\example.py": {"summary": totals}}
        value = self._coverage_result(totals, coverage_overrides=self._extended_floors(), files=files)
        self.assertEqual("PASS", value["status"], value)
        files["src/example.py"] = {"summary": totals}
        value = self._coverage_result(totals, coverage_overrides=self._extended_floors(), files=files)
        self.assertEqual("FAIL", value["status"])
        self.assertEqual(["coverage-artifact-invalid"], [x["code"] for x in value["blockers"]])

    def test_extended_policy_rejects_unsafe_paths_nonfinite_and_incomplete_floors(self) -> None:
        from tools.release.validate_python_quality import _validate_policy

        policy = _policy("0" * 64)
        policy["coverage"].update(self._extended_floors(), minimumCombinedPercent=76)
        self.assertEqual([], _validate_policy(policy))
        for path in (
            "/src/example.py",
            "../src/example.py",
            "src/../example.py",
            "src//example.py",
            "src\\example.py",
            "",
        ):
            bad = copy.deepcopy(policy)
            floors = bad["coverage"]["criticalFileFloors"]
            floors[path] = floors.pop("src/example.py")
            self.assertIn("quality-coverage-policy-invalid", {x["code"] for x in _validate_policy(bad)})
        for change in (
            {"minimumBranchPercent": float("nan")},
            {"minimumBranchPercent": 0},
            {"minimumBranchPercent": True},
            {"criticalFileFloors": {}},
            {"criticalFileFloors": {"src/example.py": {"minimumBranchPercent": 71}}},
        ):
            bad = copy.deepcopy(policy)
            bad["coverage"].update(change)
            self.assertIn("quality-coverage-policy-invalid", {x["code"] for x in _validate_policy(bad)})

    def test_modern_coverage_requires_both_line_and_combined_floors_via_actual_cli(self) -> None:
        cases = [
            (
                {
                    "num_statements": 100,
                    "covered_lines": 90,
                    "missing_lines": 10,
                    "num_branches": 100,
                    "covered_branches": 50,
                    "missing_branches": 50,
                    "percent_covered": 70.0,
                },
                "combinedPercent",
            ),
            (
                {
                    "num_statements": 100,
                    "covered_lines": 60,
                    "missing_lines": 40,
                    "num_branches": 100,
                    "covered_branches": 100,
                    "missing_branches": 0,
                    "percent_covered": 80.0,
                },
                "statementLinePercent",
            ),
        ]
        for totals, failed_metric in cases:
            with self.subTest(failed_metric=failed_metric):
                value = self._coverage_result(totals, cli=True)
                self.assertEqual("FAIL", value["status"])
                self.assertEqual([failed_metric], [x["metric"] for x in value["blockers"]])
                legacy = self._coverage_result(totals, modern=False)
                self.assertEqual("PASS" if totals["percent_covered"] >= 76 else "FAIL", legacy["status"])
                self.assertEqual("legacy-aggregate-alias", legacy["summary"]["coverage"]["interpretation"])

    def test_modern_coverage_accepts_boundary_and_reports_three_metrics(self) -> None:
        totals = {
            "num_statements": 100,
            "covered_lines": 76,
            "missing_lines": 24,
            "num_branches": 100,
            "covered_branches": 76,
            "missing_branches": 24,
            "percent_covered": 76.0,
        }
        result = self._coverage_result(totals, cli=True)
        self.assertEqual("PASS", result["status"], result)
        self.assertEqual(
            {
                "statementLinePercent": 76.0,
                "branchPercent": 76.0,
                "combinedPercent": 76.0,
                "interpretation": "explicit-combined-and-lines",
            },
            result["summary"]["coverage"],
        )

    def test_modern_coverage_missing_inconsistent_and_nonfinite_counts_refuse(self) -> None:
        valid = {
            "num_statements": 100,
            "covered_lines": 90,
            "missing_lines": 10,
            "num_branches": 20,
            "covered_branches": 10,
            "missing_branches": 10,
            "percent_covered": 83.33333333333333,
        }
        mutations = [
            lambda t: t.pop("covered_lines"),
            lambda t: t.update(covered_lines=91),
            lambda t: t.update(missing_branches=11),
            lambda t: t.update(num_branches=-1),
            lambda t: t.update(covered_lines=True),
            lambda t: t.update(num_statements=100.0),
            lambda t: t.update(num_partial_branches=21),
            lambda t: t.update(num_partial_branches=False),
            lambda t: t.update(percent_covered=99),
            lambda t: t.update(percent_covered="83.33"),
            lambda t: t.update(percent_statements_covered=85),
            lambda t: t.update(percent_branches_covered=90),
        ]
        for invalid in (float("nan"), float("inf"), float("-inf"), False, -1, 101, 10**400):
            mutations.append(lambda t, v=invalid: t.update(percent_covered=v))
            mutations.append(lambda t, v=invalid: t.update(covered_branches=v))
        for index, mutate in enumerate(mutations):
            with self.subTest(case=index):
                totals = copy.deepcopy(valid)
                mutate(totals)
                result = self._coverage_result(totals)
                self.assertEqual("FAIL", result["status"])
                self.assertEqual(["coverage-artifact-invalid"], [x["code"] for x in result["blockers"]])

    def test_modern_coverage_zero_denominators_are_explicit_and_legacy_receipts_still_work(self) -> None:
        zero = {
            "num_statements": 0,
            "covered_lines": 0,
            "missing_lines": 0,
            "num_branches": 0,
            "covered_branches": 0,
            "missing_branches": 0,
            "percent_covered": 100.0,
        }
        result = self._coverage_result(zero)
        self.assertEqual("PASS", result["status"], result)
        self.assertTrue(
            all(value == 100.0 for key, value in result["summary"]["coverage"].items() if key.endswith("Percent"))
        )
        zero.update(num_statements=10, covered_lines=8, missing_lines=2, percent_covered=80.0)
        result = self._coverage_result(zero)
        self.assertEqual("PASS", result["status"], result)
        self.assertEqual(100.0, result["summary"]["coverage"]["branchPercent"])
        self.assertEqual("PASS", self._coverage_result({"percent_covered": 80.0}, modern=False)["status"])
        self.assertEqual("FAIL", self._coverage_result({"percent_covered": 80.0})["status"])

    def test_coverage_policy_rejects_unknown_keys_invalid_floors_and_weakened_modern_floor(self) -> None:
        from tools.release.validate_python_quality import _validate_policy

        legacy = _policy("0" * 64)
        self.assertEqual([], _validate_policy(legacy))
        for key, invalid in (
            ("minimumStatementLinePercent", float("nan")),
            ("minimumCombinedPercent", 75.99),
            ("minimumCombinedPercent", float("inf")),
            ("minimumCombinedPercent", True),
            ("minimumCombinedPercent", "76"),
            ("minimumCombinedPercent", 10**400),
            ("extra", 76),
        ):
            with self.subTest(key=key, kind=type(invalid).__name__):
                policy = copy.deepcopy(legacy)
                policy["coverage"]["minimumCombinedPercent"] = 76.0
                policy["coverage"][key] = invalid
                self.assertIn("quality-coverage-policy-invalid", {x["code"] for x in _validate_policy(policy)})

    def test_current_coverage_tool_export_is_accepted_by_actual_validator_cli(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / "example.py"
            program.write_text(
                "def pick(flag):\n    if flag:\n        return 1\n    return 2\npick(True)\npick(False)\n",
                encoding="utf-8",
            )
            commands = [
                [sys.executable, "-m", "coverage", "run", "--branch", "--source", str(root), str(program)],
                [sys.executable, "-m", "coverage", "json", "-o", "export.json"],
            ]
            for command in commands:
                result = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=15, check=False)
                self.assertEqual(0, result.returncode, result.stderr)
            totals = json.loads((root / "export.json").read_text(encoding="utf-8"))["totals"]
            self.assertGreater(totals["num_statements"], 0)
            self.assertGreater(totals["num_branches"], 0)
            result = self._coverage_result(totals, cli=True)
            self.assertEqual("PASS", result["status"], result)
            self.assertEqual(100.0, result["summary"]["coverage"]["combinedPercent"])

    def test_format_json_legacy_exit_join_and_invalid_output_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src/example.py"
            source.parent.mkdir()
            source.write_text("value = 1\n")
            raw = root / "work/raw"
            raw.mkdir(parents=True)
            for name in ("ruff-correctness.stdout.json", "ruff-migration.stdout.json", "ruff-line-length.stdout.json"):
                (raw / name).write_text("[]\n")
            (raw / "mypy.stdout.txt").write_text("Success: no issues found\n")
            (raw / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 80.0}}))
            policy = _policy(_digest(source))
            policy["ruff"]["formatBaseline"] = [
                {"path": "src/example.py", "code": "FORMAT", "count": 1, "sourceDigest": _digest(source)}
            ]
            policy_path = root / "policy.json"
            policy_path.write_text(json.dumps(policy))
            run_path = root / "run.json"
            finding = {"filename": str(source), "code": "unformatted"}
            cases = (
                ("[]", 0, None),
                (json.dumps([finding]), 1, None),
                ("1 file already formatted\n", 0, None),
                ("Would reformat: src/example.py\n1 file would be reformatted\n", 1, None),
                (
                    "Would reformat: src/example.py\n2 files would be reformatted\n",
                    1,
                    "quality-format-artifact-invalid",
                ),
                ("Would reformat: src/example.py\n", 1, "quality-format-artifact-invalid"),
                ("Would reformat: src/example.py\n1 file already formatted\n", 1, "quality-format-artifact-invalid"),
                ("1 file already formatted\n1 file already formatted\n", 0, "quality-format-artifact-invalid"),
                ("[]", 1, "quality-format-exit-findings-mismatch"),
                (json.dumps([finding]), 0, "quality-format-exit-findings-mismatch"),
                ("new unrecognized display\n", 0, "quality-format-artifact-invalid"),
                ("[", 1, "quality-format-artifact-invalid"),
                (json.dumps({"diagnostics": []}), 0, "quality-format-artifact-invalid"),
                (json.dumps([{**finding, "code": "unknown"}]), 1, "quality-format-artifact-invalid"),
                (json.dumps([{**finding, "filename": "src/../../outside.py"}]), 1, "quality-format-artifact-invalid"),
                (json.dumps([finding, finding]), 1, "quality-format-artifact-invalid"),
            )
            for text, code, expected in cases:
                with self.subTest(output=text, exit=code):
                    (raw / "ruff-format.stdout.txt").write_text(text)
                    run = _run_receipt()
                    run["commands"][0]["returncode"] = code
                    run_path.write_text(json.dumps(run))
                    result = validate_quality(
                        repository_root=root,
                        policy_path=policy_path,
                        run_receipt_path=run_path,
                        work_root=root / "work",
                    )
                    if expected is None:
                        self.assertEqual(result["status"], "PASS", result["blockers"])
                    else:
                        self.assertEqual(result["status"], "FAIL")
                        self.assertIn(expected, {row["code"] for row in result["blockers"]})
            # A declared fresh invocation cannot select older invocation output.
            current = root / "work/run-current"
            current.mkdir()
            (raw / "ruff-format.stdout.txt").write_text("[]")
            run = _run_receipt()
            run["runDirectory"] = "work/run-current"
            run["artifacts"]["coverageData"] = "work/run-current/coverage.data"
            run_path.write_text(json.dumps(run))
            result = validate_quality(
                repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertEqual(result["status"], "FAIL")
            self.assertIn("quality-artifact-outside-current-run", {row["code"] for row in result["blockers"]})

    def test_validator_accepts_bound_clean_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src/example.py"
            source.parent.mkdir()
            source.write_text("value = 1\n", encoding="utf-8")
            raw = root / "work/raw"
            raw.mkdir(parents=True)
            for name in ("ruff-correctness.stdout.json", "ruff-migration.stdout.json", "ruff-line-length.stdout.json"):
                (raw / name).write_text("[]\n", encoding="utf-8")
            (raw / "ruff-format.stdout.txt").write_text("1 file already formatted\n", encoding="utf-8")
            (raw / "mypy.stdout.txt").write_text("Success: no issues found\n", encoding="utf-8")
            (raw / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 80.0}}), encoding="utf-8")
            policy_path = root / "policy.json"
            policy_path.write_text(json.dumps(_policy(_digest(source))), encoding="utf-8")
            run_path = root / "run.json"
            run_path.write_text(json.dumps(_run_receipt()), encoding="utf-8")

            result = validate_quality(
                repository_root=root,
                policy_path=policy_path,
                run_receipt_path=run_path,
                work_root=root / "work",
            )

            self.assertEqual(result["status"], "PASS", result["blockers"])

    def test_static_only_receipt_passes_without_coverage_and_keeps_every_static_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            policy_path, run_path, run = _static_only_fixture(root)

            def validate(value: dict) -> dict:
                run_path.write_text(json.dumps(value), encoding="utf-8")
                return validate_quality(
                    repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
                )

            checked = validate(run)
            self.assertEqual(checked["status"], "PASS", checked["blockers"])
            self.assertIs(True, checked["staticOnly"])
            self.assertEqual({}, checked["summary"]["coverage"])

            # Only the explicit boolean flag waives coverage; anything else keeps the existing blocker.
            for label, mutate, extra in (
                ("removed", lambda value: value.pop("staticOnly"), None),
                ("false", lambda value: value.update(staticOnly=False), None),
                ("string", lambda value: value.update(staticOnly="true"), "quality-static-only-invalid"),
                ("integer", lambda value: value.update(staticOnly=1), "quality-static-only-invalid"),
            ):
                with self.subTest(flag=label):
                    unflagged = copy.deepcopy(run)
                    mutate(unflagged)
                    checked = validate(unflagged)
                    self.assertEqual(checked["status"], "FAIL")
                    codes = {row["code"] for row in checked["blockers"]}
                    self.assertIn("coverage-artifact-missing", codes)
                    if extra:
                        self.assertIn(extra, codes)
                    self.assertNotIn("staticOnly", checked)

            # Static-only evidence still answers to the toolchain and every finding baseline.
            broken = copy.deepcopy(run)
            broken["toolchain"]["ruff"] = "0.0.0"
            self.assertIn("quality-toolchain-policy-mismatch", {row["code"] for row in validate(broken)["blockers"]})
            broken = copy.deepcopy(run)
            broken["commands"][0]["status"] = "FAIL"
            self.assertIn("quality-command-not-passing", {row["code"] for row in validate(broken)["blockers"]})
            finding = root / run["artifacts"]["ruffCorrectness"]
            finding.write_text(json.dumps([{"filename": "src/example.py", "code": "F821"}]), encoding="utf-8")
            self.assertIn("new-quality-finding", {row["code"] for row in validate(run)["blockers"]})
            finding.write_text("[]", encoding="utf-8")
            mypy = root / run["artifacts"]["mypy"]
            mypy.write_text("src/example.py:1: error: Incompatible types [assignment]\n", encoding="utf-8")
            self.assertIn("new-quality-finding", {row["code"] for row in validate(run)["blockers"]})
            mypy.write_text("Success: no issues found\n", encoding="utf-8")
            self.assertEqual(validate(run)["status"], "PASS")

            # Source inventory and command scope bind a static-only receipt like any other.
            scoped = json.loads(policy_path.read_text(encoding="utf-8"))
            scoped["tooling"] = {"paths": []}
            policy_path.write_text(json.dumps(scoped), encoding="utf-8")
            for relative in (
                "tools/release/run_python_quality.py",
                "tools/release/validate_python_quality.py",
                "tools/release/release_common.py",
                "pyproject.toml",
            ):
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_text("", encoding="utf-8")
            scoped_run = copy.deepcopy(run)
            scoped_run["packageRoot"] = "src"
            codes = {row["code"] for row in validate(scoped_run)["blockers"]}
            self.assertIn("quality-source-inventory-drift", codes)
            self.assertIn("quality-command-scope-mismatch", codes)
            self.assertFalse({"coverage-artifact-missing", "coverage-artifact-invalid"} & codes)

    def test_static_only_receipt_without_run_directory_is_blocked(self) -> None:
        # A static-only receipt is current by definition: with no coverage artifact to expose
        # borrowed output, a missing run directory must never fall through the legacy path.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            policy_path, run_path, run = _static_only_fixture(root)

            def validate(value: dict) -> dict:
                run_path.write_text(json.dumps(value), encoding="utf-8")
                return validate_quality(
                    repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
                )

            checked = validate(run)
            self.assertEqual(checked["status"], "PASS", checked["blockers"])
            for label, mutate in (
                ("removed", lambda value: value.pop("runDirectory")),
                ("empty", lambda value: value.update(runDirectory="")),
                ("null", lambda value: value.update(runDirectory=None)),
            ):
                with self.subTest(run_directory=label):
                    unbound = copy.deepcopy(run)
                    mutate(unbound)
                    checked = validate(unbound)
                    self.assertEqual(checked["status"], "FAIL")
                    self.assertEqual(checked["blockers"], [{"code": "quality-run-directory-invalid"}])

    def test_static_only_receipt_refuses_any_coverage_or_proof_claim(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            policy_path, run_path, run = _static_only_fixture(root)

            def validate(value: dict, qualified=None) -> dict:
                run_path.write_text(json.dumps(value), encoding="utf-8")
                return validate_quality(
                    repository_root=root,
                    policy_path=policy_path,
                    run_receipt_path=run_path,
                    work_root=root / "work",
                    qualified=qualified,
                )

            for label, mutate, expected in (
                (
                    "coverage-command",
                    lambda value: value["commands"].append({"id": "coverage", "status": "PASS", "returncode": 0}),
                    "quality-static-only-coverage-present",
                ),
                (
                    "coverage-artifact",
                    lambda value: value["artifacts"].update(coverage="work/run-static/coverage.json"),
                    "quality-static-only-coverage-present",
                ),
                (
                    "coverage-database-artifact",
                    lambda value: value["artifacts"].update(coverageData="work/run-static/coverage.data"),
                    "quality-static-only-coverage-present",
                ),
                (
                    "qualified-proof",
                    lambda value: value.update(qualifiedCoverage={"main": {"sha": "b" * 40}}),
                    "quality-static-only-qualified-conflict",
                ),
            ):
                with self.subTest(claim=label):
                    claimed = copy.deepcopy(run)
                    mutate(claimed)
                    checked = validate(claimed)
                    self.assertEqual(checked["status"], "FAIL")
                    self.assertIn(expected, {row["code"] for row in checked["blockers"]})

            # Leftover coverage bytes inside the invocation refuse the same way.
            invocation = root / run["runDirectory"]
            for name in ("coverage.data.host.1", "coverage.json"):
                with self.subTest(leftover=name):
                    (invocation / name).touch()
                    codes = {row["code"] for row in validate(run)["blockers"]}
                    self.assertIn("quality-static-only-coverage-present", codes)
                    (invocation / name).unlink()
            self.assertEqual(validate(run)["status"], "PASS")
            args = ci.QualityInputs(root / "index.json", "a" * 64, "cell", root / "raw.json")
            with mock.patch.object(ci, "qualification_binding", return_value=(b"{}", {"main": {"sha": "b" * 40}})):
                codes = {row["code"] for row in validate(run, args)["blockers"]}
            self.assertIn("quality-static-only-qualified-conflict", codes)

    def test_validator_rejects_new_finding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src/example.py"
            source.parent.mkdir()
            source.write_text("value = 1\n", encoding="utf-8")
            raw = root / "work/raw"
            raw.mkdir(parents=True)
            (raw / "ruff-correctness.stdout.json").write_text(
                json.dumps([{"filename": "src/example.py", "code": "F821"}]), encoding="utf-8"
            )
            for name in ("ruff-migration.stdout.json", "ruff-line-length.stdout.json"):
                (raw / name).write_text("[]\n", encoding="utf-8")
            (raw / "ruff-format.stdout.txt").write_text("", encoding="utf-8")
            (raw / "mypy.stdout.txt").write_text("", encoding="utf-8")
            (raw / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 80.0}}), encoding="utf-8")
            policy_path = root / "policy.json"
            policy_path.write_text(json.dumps(_policy(_digest(source))), encoding="utf-8")
            run_path = root / "run.json"
            run_path.write_text(json.dumps(_run_receipt()), encoding="utf-8")

            result = validate_quality(
                repository_root=root,
                policy_path=policy_path,
                run_receipt_path=run_path,
                work_root=root / "work",
            )

            self.assertEqual(result["status"], "FAIL")
            self.assertIn("new-quality-finding", {item["code"] for item in result["blockers"]})

    def test_empty_mypy_baseline_refuses_a_new_error_even_on_unchanged_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src/example.py"
            source.parent.mkdir()
            source.write_text("value = 1\n")
            raw = root / "work/raw"
            raw.mkdir(parents=True)
            for name in ("ruff-correctness.stdout.json", "ruff-migration.stdout.json", "ruff-line-length.stdout.json"):
                (raw / name).write_text("[]\n")
            (raw / "ruff-format.stdout.txt").write_text("1 file already formatted\n")
            (raw / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 80.0}}))
            (raw / "mypy.stdout.txt").write_text("src/example.py:1: error: Incompatible types [assignment]\n")
            policy_path = root / "policy.json"
            policy_path.write_text(json.dumps(_policy(_digest(source))))
            run_path = root / "run.json"
            run_path.write_text(json.dumps(_run_receipt()))
            result = validate_quality(
                repository_root=root, policy_path=policy_path, run_receipt_path=run_path, work_root=root / "work"
            )
            self.assertEqual("FAIL", result["status"])
            self.assertTrue(
                any(row["code"] == "new-quality-finding" and row["kind"] == "mypy" for row in result["blockers"])
            )


if __name__ == "__main__":
    unittest.main()
