from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from tests.package import run_packaging_smoke

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


class FoundationTests(unittest.TestCase):
    def test_package_metadata_is_stable(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = pyproject["project"]
        self.assertEqual(project["name"], "agent-lifecycle-kit")
        self.assertRegex(project["version"], r"^[0-9]+\.[0-9]+\.[0-9]+$")
        self.assertEqual(project["requires-python"], ">=3.11,<3.16")
        self.assertEqual(project["license"]["text"], "Apache-2.0")
        self.assertEqual(project["dependencies"], [])
        self.assertIn("Development Status :: 5 - Production/Stable", project["classifiers"])

    def test_version_module_matches_pyproject(self) -> None:
        from agent_lifecycle import __version__

        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(__version__, pyproject["project"]["version"])

    def test_required_foundation_files_exist(self) -> None:
        for path in [
            ".editorconfig",
            ".gitignore",
            "NOTICE",
            "LICENSE",
            "uv.lock",
            "profiles/small-context-profile.v1.json",
            "src/agent_lifecycle/py.typed",
        ]:
            self.assertTrue((ROOT / path).is_file(), path)

    def test_typed_classifier_requires_packaged_type_marker(self) -> None:
        # NEG-R03-10 Missing Type Marker
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("Typing :: Typed", pyproject["project"]["classifiers"])
        package_data = pyproject["tool"]["setuptools"]["package-data"]
        self.assertIn("py.typed", package_data["agent_lifecycle"])
        self.assertTrue((ROOT / "src/agent_lifecycle/py.typed").is_file())

    def test_reference_suite_is_declared_as_distribution_data(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        data_files = pyproject["tool"]["setuptools"]["data-files"]
        declared = {item for paths in data_files.values() for item in paths}
        expected = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / "benchmarks/reference-tasks").rglob("*")
            if path.is_file()
        }
        expected.update(
            {
                "docs/guides/ai-sdlc-integration.md",
                "docs/ru/guides/ai-sdlc-integration.md",
                "tests/cli/fixtures/external-consumer-cases.json",
            }
        )
        expected.update(
            {
                "docs/guides/deterministic-workflow-recipes.md",
                "docs/guides/lifecycle-cookbook.md",
                "docs/reference/safe-artifact-authoring.md",
                "docs/reference/workflow-continuation.md",
                "docs/reference/model-routing.md",
                "docs/reference/project-workflow-profile.md",
                "docs/ru/guides/deterministic-workflow-recipes.md",
                "docs/ru/guides/lifecycle-cookbook.md",
                "docs/ru/reference/safe-artifact-authoring.md",
                "docs/ru/reference/workflow-continuation.md",
                "docs/ru/reference/model-routing.md",
                "docs/ru/reference/project-workflow-profile.md",
            }
        )
        self.assertEqual(declared, expected)
        package_data = pyproject["tool"]["setuptools"]["package-data"]["agent_lifecycle"]
        self.assertIn("data/profiles/**/*.json", package_data)
        self.assertNotIn("profiles/project-workflow-presets/quick-change.v1.json", declared)

    def test_crlf_conversion_changes_content_addressed_fixture_identity(self) -> None:
        # NEG-R03-18 Windows CRLF Hash Drift
        lf = b'{"schemaVersion":"fixture.v1","status":"PASS"}\n'
        crlf = lf.replace(b"\n", b"\r\n")
        self.assertNotEqual(hashlib.sha256(lf).hexdigest(), hashlib.sha256(crlf).hexdigest())

    def test_uv_lock_declares_runtime_graph(self) -> None:
        lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
        self.assertEqual(lock["version"], 1)
        self.assertEqual(lock["requires-python"], ">=3.11, <3.16")
        packages = {package["name"]: package for package in lock["package"]}
        self.assertIn("agent-lifecycle-kit", packages)
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(packages["agent-lifecycle-kit"]["version"], project["project"]["version"])

    def test_foundation_ci_uses_stdlib_unittest(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertNotIn("pytest", pyproject.get("tool", {}))
        self.assertNotIn("optional-dependencies", pyproject["project"])
        # PR-0.2a moved the foundation family to the full matrix; the fast PR workflow keeps the
        # canonical stdlib discovery in unit-and-security-fast.
        matrix = (ROOT / ".github/workflows/matrix.yml").read_text(encoding="utf-8")
        foundation = matrix.split("\n  foundation:\n", 1)[1].split("\n  quality:\n", 1)[0]
        self.assertIn('"$CELL_VENV_PYTHON" tools/ci/run_unittest.py', foundation)
        self.assertIn("--start tests --top . --pattern 'test_*.py'", foundation)
        self.assertNotIn("pytest", foundation)
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        unit = " ".join(ci.split("\n  unit-and-security-fast:\n", 1)[1].split("\n  wheel-build-smoke:\n", 1)[0].split())
        self.assertIn("tools/ci/run_unittest.py --start tests --top . --pattern 'test*.py'", unit)
        self.assertNotIn("pytest", ci)

    def test_ci_runs_security_suite_and_codeql_workflow_is_pinned(self) -> None:
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        codeql = (ROOT / ".github/workflows/codeql.yml").read_text(encoding="utf-8")
        self.assertIn("-m unittest discover -s tests/security -t . -v", ci)
        self.assertIn("github/codeql-action/init@", codeql)
        self.assertIn("github/codeql-action/analyze@", codeql)

    def test_ci_workflows_lock_line_endings_before_checkout(self) -> None:
        # NEG-R03-18 Windows CRLF Hash Drift
        for path in [
            ROOT / ".github/workflows/ci.yml",
            ROOT / ".github/workflows/matrix.yml",
            ROOT / ".github/workflows/release.yml",
        ]:
            workflow = path.read_text(encoding="utf-8")
            self.assertIn("git config --global core.autocrlf false", workflow)
            self.assertLess(workflow.index("core.autocrlf false"), workflow.index("actions/checkout"))

    def test_packaging_smoke_uses_the_venv_console_directory(self) -> None:
        venv_dir = Path("test-venv")
        for platform_name, directory, executable in (
            ("win32", "Scripts", "agent-lifecycle.exe"),
            ("linux", "bin", "agent-lifecycle"),
        ):
            with self.subTest(platform=platform_name), mock.patch.object(run_packaging_smoke.sys, "platform", platform_name):
                self.assertEqual(
                    run_packaging_smoke._venv_script(venv_dir, "agent-lifecycle"),
                    venv_dir / directory / executable,
                )

    def test_release_workflow_has_packaging_smoke_producer(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("--require-hashes --no-deps --only-binary=:all: -r tools/ci/build-requirements.txt", workflow)
        self.assertIn("--no-deps --no-build-isolation -e .", workflow)
        self.assertIn("tests/package/run_packaging_smoke.py", workflow)
        self.assertIn("packaging-smoke.json", workflow)

    def test_sdist_smoke_seals_backend_install_with_or_without_uv(self) -> None:
        for uv_path in ("uv", None):
            with self.subTest(uv_path=uv_path), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                artifact = root / "example.tar.gz"
                artifact.touch()
                with (
                    mock.patch.object(run_packaging_smoke.shutil, "which", return_value=uv_path),
                    mock.patch.object(run_packaging_smoke, "_run_command", return_value=0) as run,
                    mock.patch.object(run_packaging_smoke, "_probe_type_marker", return_value=True),
                ):
                    result = run_packaging_smoke._check_artifact(
                        "sdist", artifact, sys.executable, root / "venv", [], []
                    )
                self.assertEqual(result["status"], "PASS")
                tool_install, artifact_install = (call.args[0] for call in run.call_args_list[1:3])
                self.assertEqual(tool_install[0], uv_path or str(run_packaging_smoke._venv_python(root / "venv")))
                self.assertEqual(
                    tool_install[-5:],
                    [
                        "--no-deps",
                        "--require-hashes",
                        "--only-binary=:all:",
                        "-r",
                        str(ROOT / "tools/ci/build-requirements.txt"),
                    ],
                )
                self.assertEqual(artifact_install[-3:], ["--no-deps", "--no-build-isolation", str(artifact)])

    def test_controller_unittest_runner_uses_stdlib_only(self) -> None:
        from agent_lifecycle.neutrality.test_runner import main

        had_top_level = hasattr(unittest.defaultTestLoader, "_top_level_dir")
        previous_top_level = getattr(unittest.defaultTestLoader, "_top_level_dir", None)
        unittest.defaultTestLoader._top_level_dir = str(ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                root = Path(tmp)
                suite = root / "suite"
                suite.mkdir()
                (suite / "test_sample.py").write_text(
                    "import unittest\n\n"
                    "class SampleTests(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(True)\n",
                    encoding="utf-8",
                )
                _operation_request(root / "request.json", "out/report.json")
                cwd = Path.cwd()
                try:
                    os.chdir(root)
                    result = main(
                        [
                            "--operation-request",
                            "request.json",
                            "--start-directory",
                            "suite",
                            "--pattern",
                            "test*.py",
                            "--report",
                            "out/report.json",
                        ]
                    )
                finally:
                    os.chdir(cwd)
            finally:
                if had_top_level:
                    unittest.defaultTestLoader._top_level_dir = previous_top_level
                elif hasattr(unittest.defaultTestLoader, "_top_level_dir"):
                    delattr(unittest.defaultTestLoader, "_top_level_dir")
            self.assertEqual(result, 0)
            report = json.loads((root / "out/report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["schemaVersion"], "agent-lifecycle-unittest-report.v1")
            self.assertEqual(report["suite"]["testsRun"], 1)


def _operation_request(path: Path, output_path: str) -> None:
    path.write_text(
        json.dumps(
            {
                "schemaVersion": "agent-controller-validation-operation-request.v1",
                "claimsDigest": "0" * 64,
                "claims": {
                    "runId": "run",
                    "packageId": "package",
                    "taskId": "task",
                    "attempt": 1,
                    "operationId": "validation",
                    "commandId": "command",
                    "commandOperationId": "command-operation",
                    "planDigest": "0" * 64,
                    "sourceRevision": "source",
                    "projectionDigest": "1" * 64,
                    "protocolOutputs": [
                        {
                            "id": "report",
                            "role": "report",
                            "kind": "artifact",
                            "path": output_path,
                            "schemaVersion": "agent-lifecycle-unittest-report.v1",
                            "minBytes": 2,
                            "createNoReplace": True,
                        }
                    ],
                    "generatedAt": "2026-07-22T00:00:00Z",
                },
                "signerFingerprint": "0" * 64,
                "signatureDomain": "test",
                "signature": "",
            }
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    unittest.main()
