from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from pathlib import Path

from agent_lifecycle.contracts import canonical_digest, sha256_hex, write_json_create

try:
    from .helpers import _run_cli
except ImportError:
    from helpers import _run_cli


class PlanLockCommandTests(unittest.TestCase):
    def test_freeze_prepare_keeps_artifact_root_diagnostics_out_of_candidate_and_receipt(self) -> None:
        from tests.cli.test_artifact_authoring_commands import _write_draft

        for artifact_root in ("work/old", "work/current"):
            with self.subTest(artifact_root=artifact_root), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest_path, manifest = _write_draft(root)
                manifest["package"]["artifactRoot"] = artifact_root
                manifest["workstreams"][0]["writes"].append("work/current/check.json")
                manifest["acceptance"]["evidence"] = [
                    {"id": "EV-01", "required": True, "artifactPath": "work/current/check.json"}
                ]
                _write_json(manifest_path, manifest)
                draft_bytes = manifest_path.read_bytes()

                code, payload = _run_cli(
                    [
                        "plan",
                        "freeze-prepare",
                        "--manifest",
                        "plan/plan.manifest.json",
                        "--out",
                        "candidate/plan",
                        "--repository-root",
                        str(root),
                    ]
                )

                self.assertEqual(code, 0, payload)
                self.assertEqual(payload["status"], "PASS")
                self.assertFalse(payload["authorityClaimed"])
                if artifact_root == "work/old":
                    [diagnostic] = payload["diagnostics"]
                    self.assertEqual(diagnostic["severity"], "warning")
                    self.assertEqual(diagnostic["context"]["artifactPath"], "work/current/check.json")
                else:
                    self.assertNotIn("diagnostics", payload)
                candidate_path = root / payload["candidateManifest"]
                receipt = _read_json(root / payload["artifact"]["path"])
                self.assertNotIn("diagnostics", receipt)
                self.assertNotIn("diagnostics", _read_json(candidate_path))
                self.assertEqual(payload["artifact"]["digest"], canonical_digest(receipt))
                self.assertEqual(receipt["candidateDigest"], canonical_digest(_read_json(candidate_path)))
                [entry] = [
                    entry for entry in receipt["candidateFiles"] if entry["path"] == payload["candidateManifest"]
                ]
                self.assertEqual(entry["sha256"], sha256_hex(candidate_path.read_bytes()))
                self.assertEqual(manifest_path.read_bytes(), draft_bytes)
                self.assertFalse(list(root.rglob("plan.lock.json")))

    def test_review_preflight_checks_plan_files_type_before_inventory(self) -> None:
        from agent_lifecycle.cli.plan_lock_commands import prepare_freeze_candidate
        from tests.cli.test_artifact_authoring_commands import _write_draft

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_draft(root)
            prepared = prepare_freeze_candidate(
                manifest_path="plan/plan.manifest.json", output_path="candidate/plan", repository_root=root
            )
            manifest_path = root / prepared["candidateManifest"]
            manifest = json.loads(manifest_path.read_bytes())
            manifest["planFiles"] = False
            _write_json(manifest_path, manifest)
            prep_path = root / prepared["artifact"]["path"]
            originals = manifest_path.read_bytes(), prep_path.read_bytes()

            code, payload = _run_cli(
                [
                    "plan",
                    "review-preflight",
                    "--repository-root",
                    str(root),
                    "--manifest",
                    prepared["candidateManifest"],
                    "--preparation",
                    prepared["artifact"]["path"],
                    "--packet",
                    "packet.txt",
                    "--request",
                    "request.json",
                    "--out",
                    "preflight/receipt.json",
                ]
            )

            self.assertEqual(code, 2, payload)
            self.assertEqual(payload["code"], "plan-manifest-contract-failed")
            [blocker] = payload["details"]["validation"]["blockers"]
            self.assertEqual(
                blocker["context"], {"field": "planFiles", "locus": "planFiles", "expected": "array", "actual": "boolean"}
            )
            self.assertFalse((root / "preflight").exists())
            self.assertEqual((manifest_path.read_bytes(), prep_path.read_bytes()), originals)

    def test_freeze_prepare_rejects_malformed_lists_before_reservation(self) -> None:
        from tests.cli.test_artifact_authoring_commands import _write_draft

        for field in ("readOnly", "forbiddenWrites", "planFiles"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest_path, manifest = _write_draft(root)
                manifest[field] = False
                _write_json(manifest_path, manifest)
                before = {path: path.read_bytes() for path in manifest_path.parent.iterdir()}

                code, payload = _run_cli(
                    [
                        "plan",
                        "freeze-prepare",
                        "--manifest",
                        "plan/plan.manifest.json",
                        "--out",
                        "candidate/plan",
                        "--repository-root",
                        str(root),
                    ]
                )

                self.assertEqual(code, 2, payload)
                self.assertEqual(payload["code"], "plan-manifest-contract-failed")
                [blocker] = payload["details"]["validation"]["blockers"]
                self.assertEqual(
                    blocker["context"], {"field": field, "locus": field, "expected": "array", "actual": "boolean"}
                )
                self.assertFalse((root / "candidate").exists())
                self.assertEqual({path: path.read_bytes() for path in manifest_path.parent.iterdir()}, before)

    def test_lock_create_checks_manifest_type_even_with_exact_strict_review(self) -> None:
        from agent_lifecycle.contracts.reviewer_identity_schemas import REVIEWER_REQUIRED_LOCK

        for read_only in (False, []):
            with self.subTest(read_only=read_only), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest_path, review_path = _write_strict_reviewed_package(root, read_only=read_only)
                package = (root / manifest_path).parent
                before = {path: path.read_bytes() for path in package.iterdir()}
                code, payload = _run_lock_create(root, manifest_path, review_path)
                after = {path: path.read_bytes() for path in package.iterdir()}

                if read_only is False:
                    self.assertEqual(code, 2, payload)
                    self.assertEqual(payload["code"], "plan-manifest-contract-failed")
                    [blocker] = payload["details"]["validation"]["blockers"]
                    self.assertEqual(
                        blocker["context"],
                        {"field": "readOnly", "locus": "readOnly", "expected": "array", "actual": "boolean"},
                    )
                    self.assertEqual(blocker["correctiveAction"]["kind"], "CREATE_NEW_PLAN_REVISION")
                else:
                    self.assertEqual(code, 0, payload)
                    self.assertEqual(payload["lockSchemaVersion"], REVIEWER_REQUIRED_LOCK)
                    self.assertTrue(payload["filesystemVerified"])
                    self.assertIn(_lock_path(root), after)
                    del after[_lock_path(root)]
                self.assertEqual(after, before)

    def test_plan_check_refuses_historical_tierless_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, _review_path = _write_reviewed_package(root)
            manifest = _read_json(root / manifest_path)
            del manifest["specification"]
            _write_json(root / manifest_path, manifest)
            before = (root / manifest_path).read_bytes()
            with contextlib.chdir(root):
                code, payload = _run_cli(["plan", "check", "--manifest", manifest_path])
            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "plan-completeness-failed")
            self.assertEqual((root / manifest_path).read_bytes(), before)
            self.assertFalse((root / "work").exists())

    def test_lock_create_writes_only_canonical_verified_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root)
            manifest_before = (root / manifest_path).read_bytes()
            review_before = (root / review_path).read_bytes()

            with contextlib.chdir(root):
                code, payload = _run_cli(
                    [
                        "plan",
                        "lock-create",
                        "--manifest",
                        manifest_path,
                        "--review",
                        review_path,
                    ]
                )
                check_code, check = _run_cli(
                    ["plan", "check", "--manifest", manifest_path, "--lock", payload["lockPath"]]
                )
                verify_code, verification = _run_cli(
                    [
                        "plan",
                        "verify",
                        "--manifest",
                        manifest_path,
                        "--lock",
                        payload["lockPath"],
                        "--package-root",
                        "plans/release-test",
                        "--repository-root",
                        ".",
                    ]
                )

            self.assertEqual(code, 0)
            self.assertEqual(payload["schemaVersion"], "agent-plan-lock-creation-receipt.v1")
            self.assertEqual(payload["status"], "PASS")
            self.assertTrue(payload["filesystemVerified"])
            self.assertEqual(payload["lockPath"], "plans/release-test/plan.lock.json")
            self.assertTrue((root / payload["lockPath"]).is_file())
            self.assertEqual(check_code, 0, check)
            self.assertEqual(verify_code, 0, verification)
            self.assertTrue(verification["checks"]["lock"]["result"]["filesystemVerified"])
            self.assertEqual((root / manifest_path).read_bytes(), manifest_before)
            self.assertEqual((root / review_path).read_bytes(), review_before)

    def test_lock_create_is_no_replace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root)
            args = ["plan", "lock-create", "--manifest", manifest_path, "--review", review_path]

            with contextlib.chdir(root):
                first_code, _first = _run_cli(args)
                second_code, second = _run_cli(args)

            self.assertEqual(first_code, 0)
            self.assertEqual(second_code, 2)
            self.assertEqual(second["code"], "plan-lock-exists")

    def test_lock_create_rejects_non_independent_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root, independent=False)

            with contextlib.chdir(root):
                code, payload = _run_cli(["plan", "lock-create", "--manifest", manifest_path, "--review", review_path])

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "review-not-independent")
            self.assertFalse((root / "plans/release-test/plan.lock.json").exists())

    def test_lock_create_rejects_stale_review_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root, reviewed_plan_hash="0" * 64)

            with contextlib.chdir(root):
                code, payload = _run_cli(["plan", "lock-create", "--manifest", manifest_path, "--review", review_path])

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "plan-review-digest-mismatch")
            self.assertFalse((root / "plans/release-test/plan.lock.json").exists())

    def test_lock_create_rejects_case_and_whitespace_normalized_open_findings(self) -> None:
        findings = [
            {"id": "F-0", "severity": "BLOCKER", "status": "open"},
            {"id": "F-C", "severity": "CRITICAL", "status": "open"},
            {"id": "F-1", "severity": "Medium", "status": "Open"},
            {"id": "F-2", "severity": " medium ", "status": " open "},
        ]
        for finding in findings:
            with self.subTest(finding=finding), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest_path, review_path = _write_reviewed_package(root, findings=[finding])

                code, payload = _run_lock_create(root, manifest_path, review_path)

                self.assertEqual(code, 2)
                self.assertEqual(payload["code"], "review-open-findings")
                self.assertFalse(_lock_path(root).exists())

    def test_lock_create_rejects_control_bearing_severity_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            finding = {"id": "F-3", "severity": "\tHIGH\n", "status": "OPEN"}
            manifest_path, review_path = _write_reviewed_package(root, findings=[finding])

            code, payload = _run_lock_create(root, manifest_path, review_path)

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "authority-text-control")
            self.assertFalse(_lock_path(root).exists())

    def test_lock_create_rejects_review_and_manifest_mutations_without_writing(self) -> None:
        cases = (
            ("draft", {"status": "DRAFT"}, {}, "plan-not-frozen"),
            ("reopened", {"status": "REOPENED"}, {}, "plan-not-frozen"),
            ("non-independent", {}, {"reviewer.independent": False}, "review-not-independent"),
            ("non-ready", {}, {"verdict": "CHANGES_REQUIRED"}, "plan-review-verdict-invalid"),
            ("package", {}, {"packageId": "other"}, "plan-review-package-mismatch"),
            ("revision", {}, {"planRevision": 2}, "plan-review-revision-mismatch"),
            ("incomplete", {}, {"fullReview": False}, "plan-review-incomplete"),
        )
        for name, manifest_updates, review_updates, expected_code in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest_path, review_path = _write_reviewed_package(root)
                _update_json(root / manifest_path, manifest_updates)
                _update_json(root / review_path, review_updates)

                code, payload = _run_lock_create(root, manifest_path, review_path)

                self.assertEqual(code, 2)
                self.assertEqual(payload["code"], expected_code)
                self.assertFalse(_lock_path(root).exists())

    def test_lock_create_rejects_unbound_or_changed_inputs_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root)
            manifest = _read_json(root / manifest_path)
            manifest["planFiles"].remove(review_path)
            _write_json(root / manifest_path, manifest)

            code, payload = _run_lock_create(root, manifest_path, review_path)

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "plan-review-unbound")
            self.assertFalse(_lock_path(root).exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root)
            _update_json(root / manifest_path, {"operatorNote": "changed after review"})

            code, payload = _run_lock_create(root, manifest_path, review_path)

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "plan-review-digest-mismatch")
            self.assertFalse(_lock_path(root).exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, _review_path = _write_reviewed_package(root)

            code, payload = _run_lock_create(root, manifest_path, "plans/release-test/missing-review.json")

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "repository-file-missing")
            self.assertFalse(_lock_path(root).exists())

    def test_lock_create_rejects_undeclared_entries_before_writing(self) -> None:
        cases = ("file", "directory", "symlink")
        for kind in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest_path, review_path = _write_reviewed_package(root)
                package = root / "plans/release-test"
                if kind == "file":
                    (package / "undeclared.txt").write_text("unexpected\n", encoding="utf-8")
                    expected_code = "plan-file-undeclared"
                elif kind == "directory":
                    (package / "undeclared").mkdir()
                    expected_code = "plan-directory-undeclared"
                else:
                    target = root / "outside.txt"
                    target.write_text("outside\n", encoding="utf-8")
                    (package / "undeclared-link").symlink_to(target)
                    expected_code = "plan-file-symlink"

                code, payload = _run_lock_create(root, manifest_path, review_path)

                self.assertEqual(code, 2)
                self.assertEqual(payload["code"], expected_code)
                self.assertFalse(_lock_path(root).exists())

    def test_lock_create_rejects_noncanonical_manifest_and_symlink_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _manifest_path, review_path = _write_reviewed_package(root)

            code, payload = _run_lock_create(
                root,
                "plans/release-test/../release-test/plan.manifest.json",
                review_path,
            )

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "invalid-repo-path")
            self.assertFalse(_lock_path(root).exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root)
            target = root / "outside-lock.json"
            _lock_path(root).symlink_to(target)

            code, payload = _run_lock_create(root, manifest_path, review_path)

            self.assertEqual(code, 2)
            self.assertEqual(payload["code"], "plan-file-symlink")
            self.assertFalse(target.exists())


def _run_lock_create(root: Path, manifest_path: str, review_path: str) -> tuple[int, dict]:
    with contextlib.chdir(root):
        return _run_cli(["plan", "lock-create", "--manifest", manifest_path, "--review", review_path])


def _lock_path(root: Path) -> Path:
    return root / "plans/release-test/plan.lock.json"


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise AssertionError(f"expected JSON object: {path}")
    return value


def _write_json(path: Path, value: dict) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def _update_json(path: Path, updates: dict[str, object]) -> None:
    value = _read_json(path)
    for key, replacement in updates.items():
        target = value
        parts = key.split(".")
        for part in parts[:-1]:
            nested = target.get(part)
            if not isinstance(nested, dict):
                raise AssertionError(f"expected nested object for {key}")
            target = nested
        target[parts[-1]] = replacement
    _write_json(path, value)


def _write_reviewed_package(
    root: Path,
    *,
    independent: bool = True,
    reviewed_plan_hash: str | None = None,
    findings: list[dict] | None = None,
) -> tuple[str, str]:
    package = root / "plans/release-test"
    package.mkdir(parents=True)
    manifest_rel = "plans/release-test/plan.manifest.json"
    review_rel = "plans/release-test/plan-review.json"
    plan_rel = "plans/release-test/plan.md"
    acceptance_rel = "plans/release-test/acceptance-criteria.md"
    manifest = {
        "schemaVersion": "agent-plan-manifest.v1",
        "status": "FROZEN",
        "planRevision": 3,
        "package": {
            "id": "release-test",
            "artifactRoot": "work/release-test",
            "planArtifactRoot": "plans/release-test",
        },
        "planFiles": sorted([manifest_rel, review_rel, plan_rel, acceptance_rel]),
        "packageIntegrity": {
            "required": True,
            "lockSchemaVersion": "agent-plan-lock.v2",
            "allowedUnlistedFiles": ["plan.lock.json"],
        },
        "planReview": {
            "required": True,
            "verdict": "READY_TO_FREEZE",
            "reviewedRevision": 3,
            "report": review_rel,
        },
        "specification": {"tier": "S1", "requirements": [{"id": "REQ-1", "description": "Do the work"}]},
        "acceptance": {"criteria": [{"id": "AC-1", "requirementIds": ["REQ-1"], "evidenceIds": ["EV-1"]}]},
        "validation": {"commands": ["python -m unittest"], "extraEvidence": ["EV-1"]},
        "releaseImpact": "Non-release local lock-command fixture.",
        "workstreams": [{"id": "WS-01", "owner": "worker", "dependsOn": [], "writes": ["src/example.py"]}],
    }
    review = {
        "schemaVersion": "agent-plan-review.v1",
        "reviewId": "review-test",
        "packageId": "release-test",
        "planRevision": 3,
        "reviewedPlanHash": reviewed_plan_hash or canonical_digest(manifest),
        "reviewer": {
            "id": "independent-reviewer",
            "independent": independent,
            "runId": "review-run",
            "surface": "test",
        },
        "fullReview": True,
        "verdict": "READY_TO_FREEZE",
        "findings": list(findings or []),
    }
    write_json_create(root / manifest_rel, manifest)
    write_json_create(root / review_rel, review)
    (root / plan_rel).write_text("# Plan\n", encoding="utf-8")
    (root / acceptance_rel).write_text(
        "| AC | Requirements | Evidence | Check |\n"
        "| --- | --- | --- | --- |\n"
        "| `AC-1` | `REQ-1` | `EV-1` | Required |\n",
        encoding="utf-8",
    )
    return manifest_rel, review_rel


def _write_strict_reviewed_package(root: Path, *, read_only: list[str] | bool) -> tuple[str, str]:
    from agent_lifecycle.contracts.reviewer_identity_schemas import reviewer_attestation_authority
    from agent_lifecycle.review.provenance import reviewer_observed_at
    from tests.review.test_reviewer_attestation_strict import REVIEWER, WORKER, attest, policy_for

    manifest_path, review_path = _write_reviewed_package(root)
    manifest = _read_json(root / manifest_path)
    policy = policy_for("freeze", "final-audit")
    source_revision = "a" * 40
    manifest.update(
        readOnly=read_only,
        baseRevision={"sha": source_revision},
        author={"id": WORKER[0], "runId": WORKER[1]},
        reviewerAttestationPolicy=policy,
        reviewerAttestationAuthority=reviewer_attestation_authority(policy),
    )
    digest = canonical_digest(manifest)
    review = _read_json(root / review_path)
    review.update(reviewedPlanHash=digest, reviewer=REVIEWER)
    review = attest(
        policy,
        review,
        phase="freeze",
        lineage={
            "packageId": manifest["package"]["id"],
            "planRevision": manifest["planRevision"],
            "planDigest": digest,
            "sourceRevision": source_revision,
        },
        observed=reviewer_observed_at(),
    )
    _write_json(root / manifest_path, manifest)
    _write_json(root / review_path, review)
    return manifest_path, review_path


if __name__ == "__main__":
    unittest.main()


class DefaultOutputLifecycleMatrixTests(unittest.TestCase):
    def test_reviewed_freeze_compile_integrity_and_approval_required_adoption(self) -> None:
        from agent_lifecycle.compiler import compile_task_packets
        from agent_lifecycle.freeze import verify_plan_package_integrity
        from agent_lifecycle.workflow import adopt_plan, initialize_workflow_state
        from tests.planning.test_plan_completeness import _manifest

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, review_path = _write_reviewed_package(root)
            original = _read_json(root / manifest_path)
            manifest = _manifest("S1")
            manifest.update({key: value for key, value in original.items() if key != "workstreams"})
            manifest["workstreams"][0]["owner"] = "worker"
            review = _read_json(root / review_path)
            review["reviewedPlanHash"] = canonical_digest(manifest)
            for name, value in ((manifest_path, manifest), (review_path, review)):
                (root / name).unlink()
                write_json_create(root / name, value)
            with contextlib.chdir(root):
                code, locked = _run_cli(["plan", "lock-create", "--manifest", manifest_path, "--review", review_path])
                self.assertEqual(code, 0, locked)
                protected = {
                    p.relative_to(root).as_posix(): p.read_bytes() for p in (root / "plans").rglob("*") if p.is_file()
                }
                first = compile_task_packets(root / manifest_path, write=True)
                self.assertEqual(first, compile_task_packets(root / manifest_path, write=True))
                lock = _read_json(root / locked["lockPath"])
                self.assertEqual(verify_plan_package_integrity(manifest, lock, repository_root=root)["status"], "PASS")
                state_path = root / "run.state.json"
                initialize_workflow_state(state_path, run_id="run", package_id=manifest["package"]["id"])
                adopted = adopt_plan(
                    state_path,
                    manifest_path=root / manifest_path,
                    operation_id="adopt-output",
                    expected_revision=1,
                    source_revision="source",
                    reset_tasks=False,
                    start_mode="approval-required",
                )
                self.assertEqual(adopted["phase"], "AWAITING_AUTHORIZATION")
                self.assertEqual(adopted["packageId"], manifest["package"]["id"])
                self.assertFalse(json.loads(state_path.read_text(encoding="utf-8"))["authorization"]["granted"])
                self.assertEqual(
                    {
                        p.relative_to(root).as_posix(): p.read_bytes()
                        for p in (root / "plans").rglob("*")
                        if p.is_file()
                    },
                    protected,
                )
