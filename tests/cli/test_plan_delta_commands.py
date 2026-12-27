from __future__ import annotations

import contextlib
import copy
import json
import shutil
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from agent_lifecycle.cli import main
from agent_lifecycle.cli.dispatch_planning import _phase_acceptance
from agent_lifecycle.compiler import compile_task_packets
from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.plan_manifest_schemas import MANIFEST_SCHEMA
from agent_lifecycle.freeze.package_integrity import build_plan_lock_v2
from agent_lifecycle.workflow.audit_evidence import validate_task_evidence_paths
from tests.review import synthetic_case, synthetic_full_case, write_json

_REPOSITORY = Path(__file__).resolve().parents[2]
_FROZEN_FIXTURE = Path("tests/freeze/fixtures/release-2-17-canonical-v2-plan-package")


def _run(args: list[str]) -> tuple[int, dict]:
    output = StringIO()
    with contextlib.redirect_stdout(output):
        code = main(args)
    return code, json.loads(output.getvalue())


def _manifest(path: Path, revision: int, description: str) -> None:
    path.write_text(
        json.dumps(
            {
                "package": {"id": "sample"},
                "planRevision": revision,
                "status": "FROZEN",
                "baseRevision": {"ref": "main", "sha": "a" * 40},
                "specification": {"requirements": [{"id": "R1", "description": description}]},
                "workstreams": [],
                "acceptance": {"criteria": []},
                "validation": {},
            }
        ),
        encoding="utf-8",
    )


class PlanDeltaCliTests(unittest.TestCase):
    def test_selection_then_reviewed_lock_uses_actual_composite_consumer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            synthetic_case(root, git_repository=True)
            code, packet = self._packet(root, "--baseline", "plans/r1/review.json")
            self.assertEqual(code, 0)
            self.assertEqual(packet["mode"], "DELTA_ELIGIBLE")
            code, receipt = _run(
                [
                    "plan",
                    "lock-create",
                    "--repository-root",
                    str(root),
                    "--manifest",
                    "plans/r2/plan.manifest.json",
                    "--review",
                    "plans/r2/review.json",
                ]
            )
            self.assertEqual(code, 0, receipt)
            self.assertEqual(receipt["lockSchemaVersion"], "agent-plan-lock.v3")
            lock_bytes = (root / "plans/r2/plan.lock.json").read_bytes()
            (root / "runtime.py").write_text("authorized later implementation")
            code, refused = self._packet(root, "--baseline", "plans/r1/review.json")
            self.assertEqual(code, 0)
            self.assertEqual(refused["mode"], "FULL_REQUIRED")
            self.assertEqual((root / "plans/r2/plan.lock.json").read_bytes(), lock_bytes)

    def _packet(self, root: Path, *extra: str) -> tuple[int, dict]:
        return _run(
            [
                "plan",
                "review-packet",
                "--repository-root",
                str(root),
                "--manifest",
                "plans/r2/plan.manifest.json",
                *extra,
            ]
        )

    def test_review_packet_binds_real_git_and_creates_only_advisory_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = synthetic_case(root, git_repository=True)
            code, packet = self._packet(
                root,
                "--baseline",
                "plans/r1/review.json",
                "--out",
                "packet.review-packet.json",
                "--subject-out",
                "packet.review-subject.json",
            )
            self.assertEqual(code, 0)
            self.assertEqual(packet["mode"], "DELTA_ELIGIBLE")
            subject = json.loads((root / "packet.review-subject.json").read_bytes())
            self.assertEqual(subject, case["delta"]["subject"])
            self.assertEqual(packet["candidateHash"], canonical_digest(case["manifest"]))
            self.assertFalse(packet["modelCallsStarted"])
            self.assertFalse((root / "plans/r2/plan.lock.json").exists())

    def test_default_full_packet_needs_no_baseline_or_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            synthetic_full_case(root)
            code, packet = _run(
                [
                    "plan",
                    "review-packet",
                    "--repository-root",
                    str(root),
                    "--manifest",
                    "plans/r1/plan.manifest.json",
                ]
            )
            self.assertEqual(code, 0)
            self.assertEqual(packet["mode"], "FULL")
            self.assertFalse(packet["modelCallsStarted"])

    def test_unsafe_inputs_refuse_without_any_output_or_authority_write(self):
        for mutation in ("runtime", "extra-runtime", "normative", "authority", "missing", "partial", "blocked"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                case = synthetic_case(root, git_repository=True)
                baseline = "plans/r1/review.json"
                if mutation in {"runtime", "normative", "authority"}:
                    name = {"runtime": "runtime.py", "normative": "plans/r1/plan.md", "authority": "authority.txt"}[
                        mutation
                    ]
                    (root / name).write_text("tampered")
                elif mutation == "extra-runtime":
                    (root / "extra.py").write_text("unreviewed")
                elif mutation == "missing":
                    (root / "plans/r1/plan.md").unlink()
                elif mutation == "partial":
                    baseline = "plans/r2/delta.json"
                else:
                    case["baseline"]["verdict"] = "BLOCKED"
                    write_json(root, baseline, case["baseline"])
                before = {
                    str(p.relative_to(root)): p.read_bytes()
                    for p in root.rglob("*")
                    if p.is_file() and ".git" not in p.parts
                }
                code, packet = self._packet(
                    root,
                    "--baseline",
                    baseline,
                    "--out",
                    "refused.review-packet.json",
                    "--subject-out",
                    "refused.review-subject.json",
                )
                self.assertEqual(code, 0)
                self.assertEqual(packet["mode"], "FULL_REQUIRED")
                self.assertFalse(packet["modelCallsStarted"])
                after = {
                    str(p.relative_to(root)): p.read_bytes()
                    for p in root.rglob("*")
                    if p.is_file() and ".git" not in p.parts
                }
                self.assertEqual(after, before)

    def test_outputs_cannot_target_plan_authority_or_protected_paths(self):
        def snapshot():
            result = {}
            for path in root.rglob("*"):
                if ".git" in path.parts:
                    continue
                self.assertFalse(path.is_symlink(), str(path))
                result[str(path.relative_to(root))] = None if path.is_dir() else path.read_bytes()
            return result

        for output in (
            "plans/r2/new.review-packet.json",
            ".alk/new.review-packet.json",
            "plan.lock.json",
            "plans/r2/plan.manifest.json",
        ):
            with self.subTest(output=output), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                synthetic_case(root, git_repository=True)
                before = snapshot()
                code, packet = self._packet(root, "--baseline", "plans/r1/review.json", "--out", output)
                if code == 0:
                    self.assertEqual(packet["mode"], "FULL_REQUIRED")
                    self.assertFalse(packet["modelCallsStarted"])
                else:
                    self.assertEqual(code, 2)
                self.assertEqual((root / output).exists(), str(Path(output)) in before)
                self.assertFalse((root / "plans/r2/plan.lock.json").exists())
                self.assertEqual(snapshot(), before)

    def test_composite_baseline_has_physical_evidence_and_current_source_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = synthetic_case(root, git_repository=True)
            manifest = copy.deepcopy(case["manifest"])
            manifest["planRevision"] = 3
            manifest["package"]["planArtifactRoot"] = "plans/r3"
            manifest["planFiles"] = [p.replace("r2/", "r3/") for p in manifest["planFiles"]]
            manifest["planReview"]["report"] = "plans/r3/review.json"
            seat = manifest["extensions"]["reviewPolicy"]["requiredSeats"][0]
            seat["reports"].append("plans/r3/delta.json")
            seat["current"] = "plans/r3/delta.json"
            write_json(root, "plans/r3/plan.manifest.json", manifest)
            (root / "plans/r3/plan.md").write_text("unchanged normative body")
            code, packet = _run(
                [
                    "plan",
                    "review-packet",
                    "--repository-root",
                    str(root),
                    "--manifest",
                    "plans/r3/plan.manifest.json",
                    "--baseline",
                    "plans/r2/review.json",
                ]
            )
            self.assertEqual(code, 0)
            self.assertEqual(packet["mode"], "DELTA_ELIGIBLE", packet)
            (root / "plans/r2/delta.json").write_text("{}")
            code, refused = _run(
                [
                    "plan",
                    "review-packet",
                    "--repository-root",
                    str(root),
                    "--manifest",
                    "plans/r3/plan.manifest.json",
                    "--baseline",
                    "plans/r2/review.json",
                ]
            )
            self.assertEqual(code, 0)
            self.assertEqual(refused["mode"], "FULL_REQUIRED")

    def test_delta_and_delta_check_commands(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = root / "before.json"
            after = root / "after.json"
            delta = root / "delta.json"
            _manifest(before, 1, "before")
            _manifest(after, 2, "after")
            code, payload = _run(["plan", "delta", "--before", str(before), "--after", str(after), "--out", str(delta)])
            self.assertEqual(code, 0)
            self.assertTrue(payload["reviewRequired"])
            code, checked = _run(["plan", "delta-check", "--delta", str(delta)])
            self.assertEqual(code, 0)
            self.assertEqual(checked["status"], "PASS")

    def _compile_delta_fixture(self, root: Path, manifest: dict) -> tuple[Path, Path, dict]:
        package = root / _FROZEN_FIXTURE
        package.mkdir(parents=True)
        shutil.copyfile(_REPOSITORY / _FROZEN_FIXTURE / "plan.md", package / "plan.md")
        before, lock = package / "plan.manifest.json", package / "plan.lock.json"
        write_json(root, str(before.relative_to(root)), manifest)
        write_json(root, str(lock.relative_to(root)), build_plan_lock_v2(manifest, repository_root=root))
        packet = compile_task_packets(before, repository_root=root)["packets"][0]
        return before, lock, packet

    def _bound_delta(self, root: Path, before: Path, after: Path, lock: Path) -> dict:
        def inventory() -> dict:
            return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in root.rglob("*") if path.is_file()}

        saved = inventory()
        code, result = _run(
            ["plan", "delta", "--before", str(before), "--after", str(after), "--before-lock", str(lock)]
        )
        self.assertEqual(code, 0, result)
        self.assertEqual(inventory(), saved)
        self.assertTrue(result["readOnly"])
        self.assertEqual(result["lineage"]["beforeLockDigest"], canonical_digest(json.loads(lock.read_bytes())))
        self.assertEqual(result["before"]["planDigest"], json.loads(lock.read_bytes())["manifestHash"])
        self.assertEqual(
            result["deltaDigest"], canonical_digest({k: v for k, v in result.items() if k != "deltaDigest"})
        )
        return result

    def test_native_legacy_refusals_preserve_exact_before_lock(self) -> None:
        fixture = _REPOSITORY / _FROZEN_FIXTURE
        before = json.loads((fixture / "plan.manifest.json").read_bytes())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for kind in ("evidence", "acceptance"):
                with self.subTest(kind=kind):
                    after = copy.deepcopy(before)
                    after["planRevision"] += 1
                    owner = after["workstreams"][0]
                    if kind == "evidence":
                        owner["evidenceIds"].append(None)
                    else:
                        owner["acceptanceIds"].append(42)
                        after["acceptanceCriteria"] = [
                            *before["acceptance"]["criteria"],
                            {"id": 42, "independentEvidenceIds": ["EV-1"]},
                        ]
                    manifest, _, packet = self._compile_delta_fixture(root / kind, after)
                    if kind == "evidence":
                        with self.assertRaises(LifecycleError) as caught:
                            validate_task_evidence_paths(root, after, {}, packet["task"], {}, None, [])
                        self.assertEqual(caught.exception.code, "evidence-contract-invalid")
                    else:
                        self.assertEqual(packet["acceptance"][-1]["id"], 42)
                    delta = self._bound_delta(
                        root, fixture / "plan.manifest.json", manifest, fixture / "plan.lock.json"
                    )
                    self.assertEqual(delta["status"], "BLOCKED")
                    self.assertEqual(delta["blockers"], [{"code": f"plan-delta-{kind}-route-invalid", "side": "after"}])

    def test_compiled_order_is_evidence_and_acceptance_authority(self) -> None:
        before = json.loads((_REPOSITORY / _FROZEN_FIXTURE / "plan.manifest.json").read_bytes())
        criteria = before["acceptance"]["criteria"]
        criteria.append({**criteria[0], "id": "AC-2", "evidenceIds": ["EV-2"]})
        before["acceptanceCriteria"] = copy.deepcopy(criteria)
        task = before["workstreams"][0]
        task["acceptanceIds"].append("AC-2")
        task["evidenceIds"].append("EV-2")
        before["finalAuditGates"].append("[AC-2|EV-2] The second check passes.")
        for typed in (False, True):
            with self.subTest(typed=typed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                plan = copy.deepcopy(before)
                if typed:
                    descriptor = {
                        "schemaVersion": "agent-expected-evidence.v1",
                        "kind": "command-observation",
                        "scope": "TASK",
                        "producerRequirement": "DECLARED",
                        "components": [
                            {
                                "id": "alk",
                                "repositoryPath": ".",
                                "configurationPaths": [],
                                "oraclePaths": ["oracle.txt"],
                                "buildArtifactPath": None,
                            }
                        ],
                        "requirements": {
                            "commandDigests": [canonical_digest(plan["validation"]["commands"][0])],
                            "caseIds": ["case-1"],
                        },
                    }
                    plan["acceptance"]["evidence"] = [
                        {"id": identifier, "artifactPath": f"work/{identifier}.json", "validation": descriptor}
                        for identifier in task["evidenceIds"]
                    ]
                after = copy.deepcopy(plan)
                after["planRevision"] += 1
                after["acceptanceCriteria"].reverse()
                for field in ("evidenceIds", "acceptanceIds"):
                    after["workstreams"][0][field].reverse()
                first, lock, previous = self._compile_delta_fixture(root / "before", plan)
                second, _, current = self._compile_delta_fixture(root / "after", after)
                self.assertEqual(previous["acceptance"], current["acceptance"][::-1])
                self.assertEqual(previous["task"]["evidenceIds"], current["task"]["evidenceIds"][::-1])
                if typed:
                    with self.assertRaises(LifecycleError) as caught:
                        validate_task_evidence_paths(root, after, {}, previous["task"], {}, None, [])
                    self.assertEqual(caught.exception.code, "evidence-contract-invalid")
                delta = self._bound_delta(root, first, second, lock)
                self.assertEqual(delta["status"], "PASS")
                self.assertEqual(delta["authorityImpact"]["categories"], ["acceptance", "evidence"])
                self.assertTrue(delta["reviewRequired"] and delta["newLockRequired"])

    def test_legacy_task_criteria_do_not_replace_nested_phase_criteria(self) -> None:
        before = json.loads((_REPOSITORY / _FROZEN_FIXTURE / "plan.manifest.json").read_bytes())
        after = copy.deepcopy(before)
        after["planRevision"] += 1
        after["acceptanceCriteria"] = after.pop("acceptance")["criteria"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, lock, previous = self._compile_delta_fixture(root / "before", before)
            second, _, current = self._compile_delta_fixture(root / "after", after)
            self.assertEqual(previous["acceptance"], current["acceptance"])
            self.assertEqual(_phase_acceptance(before, previous["task"]), previous["acceptance"])
            self.assertEqual(_phase_acceptance(after, current["task"]), [{"id": "AC-1"}])
            delta = self._bound_delta(root, first, second, lock)
            self.assertEqual(delta["status"], "PASS")
            self.assertEqual(delta["authorityImpact"]["categories"], ["acceptance"])
            self.assertTrue(delta["reviewRequired"] and delta["newLockRequired"])

    def test_large_evidence_reorder_returns_a_checkable_blocker(self) -> None:
        before = json.loads((_REPOSITORY / _FROZEN_FIXTURE / "plan.manifest.json").read_bytes())
        ids = [f"EV-{index}" for index in range(1, 6001)]
        before["acceptance"]["criteria"][0]["evidenceIds"] = ids
        before["workstreams"][0]["evidenceIds"] = ids
        after = copy.deepcopy(before)
        after["planRevision"] += 1
        after["workstreams"][0]["evidenceIds"] = ids[::-1]
        after["budgets"]["maxWallSeconds"] -= 1
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, lock, previous = self._compile_delta_fixture(root / "before", before)
            second, _, current = self._compile_delta_fixture(root / "after", after)
            self.assertEqual(previous["task"]["evidenceIds"], current["task"]["evidenceIds"][::-1])
            delta = self._bound_delta(root, first, second, lock)
            self.assertEqual(delta["status"], "BLOCKED")
            self.assertEqual(delta["authorityImpact"]["categories"], ["evidence", "budgets"])
            self.assertTrue(delta["reviewRequired"] and delta["newLockRequired"])
            self.assertEqual(
                delta["blockers"],
                [
                    {
                        "code": "plan-delta-obligation-changes-too-large",
                        "omitted": {"evidence": {"addedCount": 0, "removedCount": 0, "changedCount": len(ids)}},
                    }
                ],
            )
            self.assertEqual(
                [item["id"] for item in delta["changes"]["budgets"]["changed"]], ["budgets.maxWallSeconds"]
            )
            write_json(root, "delta.json", delta)
            code, checked = _run(["plan", "delta-check", "--delta", str(root / "delta.json")])
            self.assertEqual(code, 0)
            self.assertEqual(checked["status"], "PASS")
            self.assertEqual(checked["deltaStatus"], "BLOCKED")
            # Force the first refusal above the wire limit by its final LF.
            limit = len(canonical_bytes(delta))
            with patch("agent_lifecycle.planning.deltas.MAX_JSON_INPUT_BYTES", limit):
                compact = self._bound_delta(root, first, second, lock)
            self.assertLessEqual(len(canonical_bytes(compact)) + 1, limit)
            self.assertEqual(compact["changes"]["budgets"], delta["changes"]["budgets"])
            self.assertEqual(compact["blockers"][0]["omitted"]["workstreams"]["changedCount"], 1)
            receipt_path = root / "unwritable-delta.json"
            with patch("agent_lifecycle.planning.deltas.MAX_JSON_INPUT_BYTES", 1):
                code, refused = _run(
                    [
                        "plan", "delta", "--before", str(first), "--after", str(second),
                        "--before-lock", str(lock), "--out", str(receipt_path),
                    ]
                )
            self.assertEqual(code, 2, refused)
            self.assertEqual(refused["code"], "plan-delta-report-too-large")
            self.assertFalse(receipt_path.exists())

    def test_null_lineage_is_trimmed_before_discarding_observations(self) -> None:
        before = json.loads((_REPOSITORY / _FROZEN_FIXTURE / "plan.manifest.json").read_bytes())
        after = copy.deepcopy(before)
        after["planRevision"] += 1
        after["acceptance"].setdefault("evidence", []).append(
            {"id": "EV-SIZE", "artifactPath": "work/extra-evidence.json", "required": True},
        )
        after["budgets"]["maxWallSeconds"] -= 1
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, before_lock, _ = self._compile_delta_fixture(root / "before", before)
            second, after_lock, _ = self._compile_delta_fixture(root / "after", after)
            args = [
                "plan", "delta", "--before", str(first), "--after", str(second),
                "--before-lock", str(before_lock), "--after-lock", str(after_lock),
            ]
            code, complete = _run(args)
            self.assertEqual(code, 0, complete)
            limit = len(canonical_bytes(complete))
            with patch("agent_lifecycle.planning.deltas.MAX_JSON_INPUT_BYTES", limit):
                code, compact = _run(args)
            self.assertEqual(code, 0, compact)
            self.assertEqual(compact["status"], "PASS")
            self.assertEqual(compact["blockers"], [])
            self.assertEqual(compact["changes"], complete["changes"])
            self.assertEqual(compact["authorityImpact"], complete["authorityImpact"])
            self.assertEqual(compact["lineage"], {k: v for k, v in complete["lineage"].items() if v is not None})
            self.assertLessEqual(len(canonical_bytes(compact)) + 1, limit)
            write_json(root, "bounded-delta.json", compact)
            check_code, checked = _run(["plan", "delta-check", "--delta", str(root / "bounded-delta.json")])
            self.assertEqual(check_code, 0, checked)
            self.assertEqual(checked["deltaStatus"], "PASS")

    def test_bound_budget_delta_is_read_only(self) -> None:
        cases = (
            ("budgets", "maxWallSeconds", 7200, 5400, "budgets.maxWallSeconds"),
            ("orchestration", "maxReportedTokensPerRun", 450000, 475000, "orchestration.maxReportedTokensPerRun"),
            ("contextLimits", "maxReviewerPacketTokens", 10000, 12000, "contextLimits.maxReviewerPacketTokens"),
            ("contextCheckpointPolicy", "maxCheckpointsPerRun", 4, 8, "contextCheckpointPolicy.maxCheckpointsPerRun"),
            (
                "contextCheckpointPolicy",
                "targetContinuationTokens",
                2048,
                4096,
                "contextCheckpointPolicy.targetContinuationTokens",
            ),
            ("resourceBudgets", None, [{"maxInvocations": 3}], [{"maxInvocations": 4}], "resourceBudgets"),
            ("budgetPolicy", "modelTokenBudget", 100, 200, "modelTokenBudget"),
            ("developerOverview", None, "Original text", "Updated text", None),
        )
        for section, field, old, new, receipt_id in cases:
            with self.subTest(section=section, field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                before, after, lock = (root / name for name in ("before.json", "after.json", "plan.lock.json"))
                _manifest(before, 1, "same")
                prior = json.loads(before.read_bytes())
                if section != "resourceBudgets":
                    prior["schemaVersion"] = MANIFEST_SCHEMA
                prior[section] = {field: old} if field else old
                following = {**prior, "planRevision": 2, section: {field: new} if field else new}
                bound = {
                    "schemaVersion": "agent-plan-lock.v1",
                    "planRevision": 1,
                    "manifestHash": canonical_digest(prior),
                }
                for path, value in ((before, prior), (after, following), (lock, bound)):
                    path.write_text(json.dumps(value), encoding="utf-8")
                saved = {path: (path.read_bytes(), path.stat().st_mode) for path in root.iterdir()}

                code, delta = _run(
                    ["plan", "delta", "--before", str(before), "--after", str(after), "--before-lock", str(lock)]
                )
                self.assertEqual(code, 0, delta)
                self.assertEqual(delta["status"], "PASS")
                self.assertEqual(delta["before"]["planDigest"], bound["manifestHash"])
                self.assertEqual(delta["after"]["planDigest"], canonical_digest(following))
                self.assertEqual(delta["lineage"]["beforeLockDigest"], canonical_digest(bound))
                self.assertTrue(delta["readOnly"])
                self.assertIs(delta["reviewRequired"], receipt_id is not None)
                self.assertIs(delta["newLockRequired"], receipt_id is not None)
                self.assertEqual(delta["authorityImpact"]["categories"], ["budgets"] if receipt_id else [])
                changed = (
                    [{"id": receipt_id, "beforeDigest": canonical_digest(old), "afterDigest": canonical_digest(new)}]
                    if receipt_id
                    else []
                )
                self.assertEqual(
                    delta["changes"]["budgets"],
                    {"added": [], "removed": [], "changed": changed, "changedCount": len(changed)},
                )
                self.assertEqual({path: (path.read_bytes(), path.stat().st_mode) for path in root.iterdir()}, saved)


if __name__ == "__main__":
    unittest.main()
