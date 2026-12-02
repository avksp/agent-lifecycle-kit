"""Validate canonical stdlib test discovery and CI security boundaries."""

from __future__ import annotations

import argparse
import ast
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

from release_common import digest_value, file_identity, write_json

VALIDATION_SCHEMA = "agent-ci-security-validation.v1"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
USES_RE = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s#]+)(?:\s+#\s*(.*))?\s*$")
VERSION_COMMENT_RE = re.compile(r"\bv\d+(?:\.\d+){0,2}\b")
REQUIRED_WORKFLOWS = ("ci.yml", "matrix.yml", "release.yml", "publish.yml", "codeql.yml")
REQUIRED_TEST_PACKAGES = (
    "tests",
    "tests/security",
)
QUALIFICATION_SCRIPT = "qualify_pr_evidence"
FAST_CI_RUNNER_MARKER = "tools/ci/run_unittest.py --start tests --top . --pattern 'test*.py'"
SECURITY_SUITE_MARKER = "-m unittest discover -s tests/security -t . -v"
STATIC_QUALITY_MARKER = (
    "tools/release/run_python_quality.py --policy policy/python-quality.json "
    "--package-root src/agent_lifecycle --tests-root tests --test-top-level ."
)
PACKAGING_SMOKE_MARKER = "tests/package/run_packaging_smoke.py"
FAST_CI_JOBS = ("lint-and-types", "unit-and-security-fast", "wheel-build-smoke", "macos-smoke")
# Structural model of a fast job. Only a plain allow-listed key may sit at the job (4 spaces), list item (6 spaces,
# ``- ``) or step (8 spaces) indent; lines at ten or more spaces are block scalar content and never keys.
FAST_JOB_KEYS = frozenset(
    {
        "name",
        "runs-on",
        "timeout-minutes",
        "needs",
        "steps",
        "env",
        "defaults",
        "strategy",
        "concurrency",
        "permissions",
        "container",
        "services",
        "uses",
        "outputs",
    }
)
FAST_STEP_KEYS = frozenset(
    {
        "name",
        "uses",
        "run",
        "env",
        "with",
        "if",
        "shell",
        "id",
        "working-directory",
        "timeout-minutes",
        "continue-on-error",
    }
)
FAST_KEY_RES = {
    4: re.compile(r"^ {4}([A-Za-z][A-Za-z0-9_-]*):"),
    6: re.compile(r"^ {6}- ([A-Za-z][A-Za-z0-9_-]*):"),
    8: re.compile(r"^ {8}([A-Za-z][A-Za-z0-9_-]*):"),
}
# A job-level ``if``, quoted or not, keeps its historical blocker code beside the structural one.
JOB_IF_RE = re.compile(r"""^(?:if|"if"|'if')\s*:""")
# A YAML comment runs from a ``#`` that opens a line or follows whitespace to the end of that line.
YAML_COMMENT_RE = re.compile(r"(?m)(?:^|[ \t])#.*$")
# Block scalar introducers such as ``|``, ``>-`` or ``|2-`` carry no command text themselves.
BLOCK_SCALAR_RE = re.compile(r"^[|>][1-9+-]*$")
# A step condition depends on run state only through a function call or a context property; anything else
# (``false``, ``0``, ``null``, ``~``, ``!true``, ``1 == 2``, ...) is a constant that may pin the step off.
RUN_STATE_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*\s*\(|\b(?:github|env|steps|needs|vars|job|runner|inputs|matrix)\s*\."
)
QUOTED_LITERAL_RE = re.compile("'[^']*'|\"[^\"]*\"")
BOOLEAN_CONSTANT_RE = re.compile(r"\b(?:true|false|null)\b", re.IGNORECASE)
# A step whose run block carries one of these commands must actually run.
FAST_STEP_MARKERS = (
    FAST_CI_RUNNER_MARKER,
    SECURITY_SUITE_MARKER,
    STATIC_QUALITY_MARKER,
    "validate_python_quality.py",
    PACKAGING_SMOKE_MARKER,
)


def validate_ci_security(
    *,
    workflow_root: Path,
    tests_root: Path,
    repository_root: Path | None = None,
) -> dict[str, Any]:
    """Validate workflow pinning, test discovery and mutation tripwires."""

    root = (repository_root or Path.cwd()).resolve()
    workflows = workflow_root if workflow_root.is_absolute() else root / workflow_root
    tests = tests_root if tests_root.is_absolute() else root / tests_root
    checks: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []

    workflow_result = _validate_workflows(workflows, root)
    checks.extend(workflow_result["checks"])
    blockers.extend(workflow_result["blockers"])

    test_result = _validate_test_loader(root, tests)
    checks.extend(test_result["checks"])
    blockers.extend(test_result["blockers"])

    body = {
        "schemaVersion": VALIDATION_SCHEMA,
        "status": "PASS" if not blockers else "FAIL",
        "workflowRoot": workflows.relative_to(root).as_posix() if workflows.is_relative_to(root) else workflows.name,
        "testsRoot": tests.relative_to(root).as_posix() if tests.is_relative_to(root) else tests.name,
        "workflows": workflow_result["workflows"],
        "testInventory": test_result["inventory"],
        "loader": test_result["loader"],
        "securitySuite": test_result["securitySuite"],
        "mutationChecks": test_result["mutationChecks"],
        "checks": checks,
        "blockers": blockers,
        "productionPromotionClaimed": False,
    }
    return {**body, "validationDigest": digest_value(body)}


def _job_source(text: str, job: str) -> str:
    """Return the raw body of one top-level workflow job."""

    block = re.search(rf"(?ms)^  {re.escape(job)}:\n(.*?)(?=^  [\w-]+:\n|\Z)", text)
    return block.group(1) if block else ""


def _job_block(text: str, job: str) -> str:
    """Return the whitespace-normalized body of one top-level workflow job."""

    return " ".join(_job_source(text, job).split())


def _ci_discovery_blockers(text: str, relative: str) -> list[dict[str, str]]:
    """Validate the full-matrix workflow: every family keeps its own discovery and no reuse proof."""

    jobs = {role: _job_block(text, role) for role in ("test", "foundation", "quality")}
    markers = {
        "test": FAST_CI_RUNNER_MARKER,
        "foundation": "tools/ci/run_unittest.py --start tests --top . --pattern 'test_*.py'",
        "quality": STATIC_QUALITY_MARKER,
    }
    blockers = [
        {"code": "canonical-test-top-level-missing", "path": relative, "job": role}
        for role, marker in markers.items()
        if marker not in jobs[role]
    ]
    if "--qualified-coverage" in jobs["quality"]:
        blockers.append({"code": "full-quality-uses-reuse-proof", "path": relative, "job": "quality"})
    if SECURITY_SUITE_MARKER not in jobs["test"]:
        blockers.append({"code": "security-suite-not-directly-run", "path": relative, "job": "test"})
    if QUALIFICATION_SCRIPT in text:
        blockers.append({"code": "matrix-workflow-uses-qualification-script", "path": relative})
    return blockers


def _expression(value: str) -> str:
    """Strip YAML quotes and an ``${{ }}`` wrapper from a scalar value."""

    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    return text


def _reads_run_state(condition: str) -> bool:
    """Return whether a step condition depends on run state instead of on a constant.

    ``always() && ...``, ``failure()`` and ``steps.x.outcome ...`` qualify. A condition without any function call
    or context property is a constant, and a boolean constant mixed into one pins it the same way.
    """

    expression = QUOTED_LITERAL_RE.sub("''", _expression(condition))
    return bool(RUN_STATE_RE.search(expression)) and not BOOLEAN_CONSTANT_RE.search(expression)


def _fast_job_steps(text: str, job: str) -> tuple[list[dict[str, Any]], list[tuple[int, int, str]]]:
    """Parse one fast job into steps and collect every key line that is not a plain allow-listed key.

    Each step records its ``name`` or ``uses`` text, the 1-based ``line`` of its first key, its ``if`` and
    ``continue-on-error`` values and its ``runs``: whitespace-normalized ``run`` content, comments removed. Lines
    at ten or more spaces are block scalar content of the run block above them and never keys. The second result
    lists unexpected keys as ``(line, indent, text)``; quoted, escaped, anchored, duplicated and unknown keys
    all fail the same plain-key test.
    """

    header = re.search(rf"(?m)^  {re.escape(job)}:\n", text)
    source = _job_source(text, job)
    if header is None or not source:
        return [], []
    first_line = text.count("\n", 0, header.end()) + 1
    steps: list[dict[str, Any]] = []
    unexpected: list[tuple[int, int, str]] = []
    job_keys: set[str] = set()
    step: dict[str, Any] | None = None
    step_keys: set[str] = set()
    in_run = False
    for offset, raw in enumerate(source.splitlines()):
        line = YAML_COMMENT_RE.sub("", raw)
        content = line.strip()
        if not content:
            # Blank lines and YAML comments are never keys; inside a run block they are empty content.
            continue
        number = first_line + offset
        indent = len(line) - len(line.lstrip(" "))
        if indent >= 10:
            if in_run and step is not None:
                step["runs"][-1].append(content)
            continue
        in_run = False
        pattern = FAST_KEY_RES.get(indent)
        if pattern is None:
            continue
        found = pattern.match(line)
        key = found.group(1) if found else None
        value = line[found.end() :].strip() if found else ""
        if indent == 4:
            allowed, seen = FAST_JOB_KEYS, job_keys
        else:
            if indent == 6 or step is None:
                # A list item opens a step; an orphan step key still gets one so its run content is kept.
                step = {"name": "", "line": number, "keys": {}, "runs": []}
                step_keys = set()
                steps.append(step)
            allowed, seen = FAST_STEP_KEYS, step_keys
        if key is None or key not in allowed or key in seen:
            if ":" in line:
                unexpected.append((number, indent, content))
            continue
        seen.add(key)
        if indent != 4:
            if key in ("name", "uses") and not step["name"]:
                step["name"] = _expression(value)
            elif key == "run":
                in_run = True
                step["runs"].append([] if not value or BLOCK_SCALAR_RE.fullmatch(value) else [value])
            elif key in ("if", "continue-on-error"):
                step["keys"][key] = value
    for step in steps:
        # Each run block becomes one whitespace-normalized command text, whatever its scalar style.
        step["runs"] = [" ".join(" ".join(parts).split()) for parts in step["runs"]]
    return steps, unexpected


def _runs(runs: list[str], marker: str) -> bool:
    """Return whether one run block of a job carries the marker."""

    return any(marker in run for run in runs)


def _ineffective(step: dict[str, Any]) -> bool:
    """Return whether a marker-bearing step can be skipped or have its failure ignored."""

    condition = step["keys"].get("if")
    if condition is not None and not _reads_run_state(condition):
        return True
    return _expression(step["keys"].get("continue-on-error", "false")).lower() != "false"


def _fast_ci_blockers(text: str, relative: str) -> list[dict[str, Any]]:
    """Validate the fast PR workflow structurally: plain allow-listed keys, markers only inside run blocks."""

    blockers: list[dict[str, Any]] = []
    parsed = {job: _fast_job_steps(text, job) for job in FAST_CI_JOBS}
    for job, (_, unexpected) in parsed.items():
        for number, indent, content in unexpected:
            blocker = {"code": "fast-ci-unexpected-key", "path": relative, "job": job, "line": number, "text": content}
            blockers.append(blocker)
            if indent == 4 and JOB_IF_RE.match(content):
                blockers.append({**blocker, "code": "fast-ci-job-conditional"})
    # Required markers must be run content: a step name, env or with value, or a comment never satisfies one.
    runs = {job: [run for step in steps for run in step["runs"]] for job, (steps, _) in parsed.items()}
    unit = runs["unit-and-security-fast"]
    if not _runs(unit, FAST_CI_RUNNER_MARKER):
        blockers.append({"code": "canonical-test-top-level-missing", "path": relative, "job": "unit-and-security-fast"})
    if not _runs(unit, SECURITY_SUITE_MARKER):
        blockers.append({"code": "security-suite-not-directly-run", "path": relative, "job": "unit-and-security-fast"})
    lint = runs["lint-and-types"]
    if not _runs(lint, STATIC_QUALITY_MARKER):
        blockers.append({"code": "canonical-test-top-level-missing", "path": relative, "job": "lint-and-types"})
    if not _runs([run for run in lint if STATIC_QUALITY_MARKER in run], "--static-only"):
        blockers.append({"code": "fast-ci-static-only-missing", "path": relative, "job": "lint-and-types"})
    if not _runs(lint, "validate_python_quality.py"):
        blockers.append({"code": "quality-evidence-not-validated", "path": relative, "job": "lint-and-types"})
    if not _runs(runs["wheel-build-smoke"], PACKAGING_SMOKE_MARKER):
        blockers.append({"code": "packaging-smoke-missing", "path": relative, "job": "wheel-build-smoke"})
    # Forbidden markers keep the raw text, which is a superset, so a comment cannot hide one either.
    if "--qualified-coverage" in _job_block(text, "lint-and-types"):
        blockers.append({"code": "fast-quality-uses-reuse-proof", "path": relative, "job": "lint-and-types"})
    # A step that carries a required command must actually run: no continue-on-error and no constant condition.
    for job, (steps, _) in parsed.items():
        for step in steps:
            if _ineffective(step) and any(_runs(step["runs"], marker) for marker in FAST_STEP_MARKERS):
                blockers.append(
                    {
                        "code": "fast-ci-step-ineffective",
                        "path": relative,
                        "job": job,
                        "step": step["name"],
                        "line": step["line"],
                    }
                )
    if QUALIFICATION_SCRIPT in text:
        blockers.append({"code": "pr-workflow-uses-qualification-script", "path": relative})
    return blockers


def _validate_workflows(workflow_root: Path, repository_root: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    workflows: list[dict[str, Any]] = []
    if not workflow_root.is_dir():
        blocker = {"code": "workflow-root-missing", "path": workflow_root.name}
        return {"checks": [{"id": "workflow-root", "status": "FAIL"}], "blockers": [blocker], "workflows": []}

    paths = sorted(path for path in workflow_root.iterdir() if path.suffix in {".yml", ".yaml"} and path.is_file())
    names = {path.name for path in paths}
    missing = [name for name in REQUIRED_WORKFLOWS if name not in names]
    checks.append({"id": "required-workflows", "status": "PASS" if not missing else "FAIL", "missing": missing})
    blockers.extend({"code": "required-workflow-missing", "path": name} for name in missing)

    for path in paths:
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(repository_root).as_posix() if path.is_relative_to(repository_root) else path.name
        identity = file_identity(path)
        workflow_blockers: list[dict[str, Any]] = []
        if "pull_request_target" in text:
            workflow_blockers.append({"code": "unsafe-pull-request-trigger", "path": relative})
        if "permissions:" not in text or not re.search(
            r"permissions:\s*\n(?:[^\n]*\n){0,8}?\s+contents:\s+read\b", text
        ):
            workflow_blockers.append({"code": "workflow-permissions-not-explicit", "path": relative})

        action_checks = []
        lines = text.splitlines()
        for index, line in enumerate(lines):
            match = USES_RE.match(line)
            if not match:
                continue
            action_ref, comment = match.groups()
            action, separator, revision = action_ref.partition("@")
            action_check = {"action": action, "revision": revision, "versionComment": comment or ""}
            if not separator or not SHA_RE.fullmatch(revision):
                action_check["status"] = "FAIL"
                workflow_blockers.append(
                    {"code": "action-reference-not-immutable", "path": relative, "action": action_ref}
                )
            elif not comment or not VERSION_COMMENT_RE.search(comment):
                action_check["status"] = "FAIL"
                workflow_blockers.append({"code": "action-version-comment-missing", "path": relative, "action": action})
            else:
                action_check["status"] = "PASS"
            if action == "actions/checkout":
                nearby = "\n".join(lines[index : index + 10])
                if "persist-credentials: false" not in nearby:
                    action_check["status"] = "FAIL"
                    workflow_blockers.append({"code": "checkout-credentials-not-disabled", "path": relative})
            action_checks.append(action_check)
        if "persist-credentials: true" in text:
            workflow_blockers.append({"code": "checkout-credentials-enabled", "path": relative})
        if path.name in {"matrix.yml", "release.yml"} and (
            "python -m unittest discover" not in text or "-t ." not in text
        ):
            workflow_blockers.append({"code": "canonical-test-top-level-missing", "path": relative})
        if path.name == "matrix.yml":
            workflow_blockers.extend(_ci_discovery_blockers(text, relative))
        if path.name == "ci.yml":
            workflow_blockers.extend(_fast_ci_blockers(text, relative))
        if path.name == "codeql.yml":
            codeql_actions = ("github/codeql-action/init", "github/codeql-action/analyze")
            for action in codeql_actions:
                if not any(item["action"] == action and item["status"] == "PASS" for item in action_checks):
                    workflow_blockers.append(
                        {"code": "codeql-action-missing-or-unpinned", "path": relative, "action": action}
                    )
            revisions = {
                item["revision"]
                for item in action_checks
                if item["action"] in codeql_actions and item["status"] == "PASS"
            }
            if len(revisions) > 1:
                workflow_blockers.append(
                    {"code": "codeql-action-revision-mismatch", "path": relative, "revisions": sorted(revisions)}
                )
        status = "PASS" if not workflow_blockers else "FAIL"
        checks.append({"id": f"workflow:{relative}", "status": status, "actionCount": len(action_checks)})
        blockers.extend(workflow_blockers)
        workflows.append({**identity, "path": relative, "actions": action_checks, "status": status})

    dependabot = repository_root / ".github/dependabot.yml"
    if not dependabot.is_file():
        checks.append({"id": "dependabot", "status": "FAIL"})
        blockers.append({"code": "dependabot-config-missing"})
    else:
        text = dependabot.read_text(encoding="utf-8")
        required = ("version: 2", "package-ecosystem: github-actions", "package-ecosystem: pip", "schedule:")
        missing = [value for value in required if value not in text]
        checks.append({"id": "dependabot", "status": "PASS" if not missing else "FAIL", "missing": missing})
        blockers.extend({"code": "dependabot-config-incomplete", "value": value} for value in missing)
    return {"checks": checks, "blockers": blockers, "workflows": workflows}


def _validate_test_loader(repository_root: Path, tests_root: Path) -> dict[str, Any]:
    files = sorted(path for path in tests_root.rglob("test*.py") if path.is_file()) if tests_root.is_dir() else []
    inventory = _test_inventory(files)
    checks: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    loader = unittest.TestLoader()
    loader_errors: list[str] = []
    try:
        suite = loader.discover(str(tests_root), pattern="test*.py", top_level_dir=str(repository_root))
        discovered = suite.countTestCases()
        loader_errors = list(loader.errors)
    except Exception as exc:
        discovered = 0
        loader_errors = [type(exc).__name__]
    expected = inventory["expectedCaseCount"]
    loader_status = (
        "PASS" if not loader_errors and discovered >= expected and inventory["topLevelFunctionCount"] == 0 else "FAIL"
    )
    checks.append({"id": "canonical-test-loader", "status": loader_status})
    if loader_errors:
        blockers.append({"code": "test-loader-failure", "errors": loader_errors})
    if discovered < expected:
        blockers.append({"code": "test-case-count-below-inventory", "expected": expected, "discovered": discovered})
    if inventory["topLevelFunctionCount"]:
        blockers.append({"code": "top-level-test-functions-not-collected", "count": inventory["topLevelFunctionCount"]})

    security_suite = unittest.TestLoader()
    security_errors: list[str] = []
    security_count = 0
    security_root = tests_root / "security"
    try:
        security = security_suite.discover(str(security_root), pattern="test*.py", top_level_dir=str(repository_root))
        security_count = security.countTestCases()
        security_errors = list(security_suite.errors)
    except Exception as exc:
        security_errors = [type(exc).__name__]
    security_status = "PASS" if security_count > 0 and not security_errors else "FAIL"
    checks.append({"id": "security-test-loader", "status": security_status, "tests": security_count})
    if security_errors or security_count == 0:
        blockers.append({"code": "security-test-suite-not-loaded", "errors": security_errors, "tests": security_count})

    mutation_checks = _mutation_checks()
    for mutation in mutation_checks:
        checks.append({"id": f"mutation:{mutation['id']}", "status": mutation["status"]})
        if mutation["status"] != "PASS":
            blockers.append({"code": "test-loader-mutation-not-detected", "mutation": mutation["id"]})
    return {
        "checks": checks,
        "blockers": blockers,
        "inventory": inventory,
        "loader": {"expectedCaseCount": expected, "discoveredCaseCount": discovered, "loaderErrors": loader_errors},
        "securitySuite": {"tests": security_count, "loaderErrors": security_errors},
        "mutationChecks": mutation_checks,
    }


def _test_inventory(files: list[Path]) -> dict[str, Any]:
    class_methods = 0
    top_level_functions = 0
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.as_posix())
        except (OSError, SyntaxError):
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                top_level_functions += 1
            if isinstance(node, ast.ClassDef):
                class_methods += sum(
                    1
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test")
                )
    return {
        "fileCount": len(files),
        "expectedCaseCount": class_methods + top_level_functions,
        "classMethodCount": class_methods,
        "topLevelFunctionCount": top_level_functions,
        "files": [path.as_posix() for path in files],
    }


def _mutation_checks() -> list[dict[str, Any]]:
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tests = root / "tests"
        package = tests / "pkg"
        package.mkdir(parents=True)
        (package / "test_missing_marker.py").write_text(
            "class Sample:\n    def test_case(self):\n        pass\n", encoding="utf-8"
        )
        results.append(_mutation_result("missing-package-marker", tests, expected=1, require_error=False))

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tests = root / "tests"
        failing = tests / "failing"
        failing.mkdir(parents=True)
        (tests / "__init__.py").write_text("", encoding="utf-8")
        (failing / "__init__.py").write_text("", encoding="utf-8")
        (failing / "test_import_failure.py").write_text("raise ImportError('fixture failure')\n", encoding="utf-8")
        results.append(_mutation_result("failing-import", tests, expected=0, require_error=True))

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tests = root / "tests"
        function_only = tests / "function_only"
        function_only.mkdir(parents=True, exist_ok=True)
        (function_only / "__init__.py").write_text("", encoding="utf-8")
        (function_only / "test_function_only.py").write_text("def test_ignored():\n    pass\n", encoding="utf-8")
        results.append(_mutation_result("uncollected-top-level-function", tests, expected=1, require_error=False))
    return results


def _mutation_result(identifier: str, tests_root: Path, *, expected: int, require_error: bool) -> dict[str, Any]:
    loader = unittest.TestLoader()
    try:
        suite = loader.discover(str(tests_root), pattern="test*.py", top_level_dir=str(tests_root.parent))
        discovered = suite.countTestCases()
    except Exception:
        discovered = 0
    inventory = _test_inventory(sorted(tests_root.rglob("test*.py")))
    detected = (
        bool(loader.errors) if require_error else discovered != expected or inventory["topLevelFunctionCount"] > 0
    )
    return {
        "id": identifier,
        "status": "PASS" if detected else "FAIL",
        "discovered": discovered,
        "errors": len(loader.errors),
        "topLevelFunctionCount": inventory["topLevelFunctionCount"],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflow-root", required=True)
    parser.add_argument("--tests-root", required=True)
    parser.add_argument("--evidence", required=True)
    args = parser.parse_args()
    payload = validate_ci_security(workflow_root=Path(args.workflow_root), tests_root=Path(args.tests_root))
    write_json(Path(args.evidence), payload)
    return 0 if payload["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
