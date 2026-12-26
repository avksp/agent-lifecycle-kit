from __future__ import annotations

import json
import unittest
from pathlib import Path

from agent_lifecycle.contracts import canonical_bytes, canonical_digest
from agent_lifecycle.planning.manifest_contract import plan_artifact_root_diagnostics, validate_plan_manifest_contract

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/planning/fixtures/canonical-plan-manifest.v1.json"


class ManifestContractTests(unittest.TestCase):
    def test_artifact_root_advisory_requires_a_concrete_covered_path_and_unique_owner(self) -> None:
        manifest = {
            "package": {"artifactRoot": "work/current"},
            "acceptance": {
                "evidence": [
                    {"id": "inside", "required": True, "artifactPath": "work/current/check.json"},
                    {"id": "optional", "required": False, "artifactPath": "work/current-old/check.json"},
                    {"id": "unowned", "required": True, "artifactPath": "work/current-old/check.json"},
                    {"id": "ambiguous", "required": True, "artifactPath": "work/current-old/check.json"},
                    {"id": "uncovered", "required": True, "artifactPath": "work/current-old-other/check.json"},
                    {"id": "uri", "required": True, "artifactPath": "https://example.test/check.json"},
                    {"id": "template", "required": True, "artifactPath": "work/current-old/{attempt}/check.json"},
                    {"id": "partial", "required": True},
                    {"id": "duplicate", "required": True, "artifactPath": "work/current-old/check.json"},
                    {"id": "duplicate", "required": True, "artifactPath": "work/current-old/other.json"},
                    {"id": "drift", "required": True, "artifactPath": "work/current-old/check.json"},
                    {"id": "drift", "required": True},
                    {"id": "drift", "required": False, "artifactPath": "work/current-old/optional.json"},
                ]
            },
            "workstreams": [
                {
                    "id": "WS-01",
                    "evidenceIds": [
                        "inside",
                        "optional",
                        "ambiguous",
                        "uncovered",
                        "uri",
                        "template",
                        "partial",
                        "duplicate",
                        "drift",
                        None,
                    ],
                    "writes": ["src/product.py", "work/current", "work/current-old"],
                },
                {"id": "WS-02", "evidenceIds": ["ambiguous"], "writes": ["tests"]},
                {"id": "WS-03", "evidenceIds": None, "writes": ["notes"]},
            ],
        }
        before = canonical_digest(manifest)
        [diagnostic] = plan_artifact_root_diagnostics(manifest)
        self.assertEqual(diagnostic["code"], "plan-evidence-outside-artifact-root")
        self.assertEqual(diagnostic["severity"], "warning")
        self.assertEqual(
            diagnostic["context"],
            {
                "evidenceId": "drift",
                "workstreamId": "WS-01",
                "artifactRoot": "work/current",
                "artifactPath": "work/current-old/check.json",
                "sourceField": "acceptance.evidence[10].artifactPath",
                "taskArtifactPaths": "defaulted",
            },
        )
        self.assertEqual(canonical_digest(manifest), before)
        manifest["package"]["artifactRoot"] = "../unresolved"
        self.assertEqual(plan_artifact_root_diagnostics(manifest), [])

    def test_artifact_root_advisory_bounds_the_serialized_list(self) -> None:
        task = {"id": "WS-01", "writes": ["work/other"], "evidenceIds": ["first", "second"]}
        entries = [
            {"id": evidence_id, "required": True, "artifactPath": f"work/other/{evidence_id}.json"}
            for evidence_id in task["evidenceIds"]
        ]
        manifest = {
            "package": {"artifactRoot": "work/current"},
            "acceptance": {"evidence": entries},
            "workstreams": [task],
        }
        budget = 64 * 1024
        initial = plan_artifact_root_diagnostics(manifest)
        slack = budget - len(canonical_bytes(initial))
        task["evidenceIds"][1] = entries[1]["id"] = "second" + "x" * slack
        self.assertEqual(len(canonical_bytes(plan_artifact_root_diagnostics(manifest))), budget)

        task["evidenceIds"][1] = entries[1]["id"] = entries[1]["id"] + "x"
        self.assertEqual(plan_artifact_root_diagnostics(manifest), initial[:1])

    def test_artifact_roles_are_closed_and_paths_are_unique_and_safe(self) -> None:
        cases = [
            [],
            {"result": "work/result.json"},
            {"result": "work/result.json", "review": "work/review.json", "log": "work/log.json"},
            {"result": "work/result.json", "review": "work/RESULT.json"},
            {"result": "../result.json", "review": "work/review.json"},
            {"result": "/tmp/result.json", "review": "work/review.json"},
            {"result": "work/{other}/result.json", "review": "work/review.json"},
            {"result": "tests/planning/fixtures/canonical-plan/plan.md", "review": "work/review.json"},
        ]
        for paths in cases:
            with self.subTest(paths=paths):
                manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
                manifest["workstreams"][0]["artifactPaths"] = paths
                self.assertEqual(validate_plan_manifest_contract(manifest)["status"], "FAIL")

    def test_artifact_attempt_templates_remain_valid_and_readonly_paths_protected(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["workstreams"][0]["artifactPaths"] = {
            "result": "work/attempt-{attempt}/result.json",
            "review": "work/attempt-{attempt}/review.json",
        }
        self.assertEqual(validate_plan_manifest_contract(manifest)["status"], "PASS")
        manifest["readOnly"] = ["work/attempt-{attempt}/result.json"]
        self.assertIn("plan-output-conflict", _codes(validate_plan_manifest_contract(manifest)))

    def test_plan_review_round_budget_is_bounded_and_boolean_safe(self) -> None:
        for value in (True, False, 0, -1, 11):
            with self.subTest(value=value):
                manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
                manifest["orchestration"] = {"maxPlanReviewRounds": value}
                self.assertIn("plan-review-round-budget-invalid", _codes(validate_plan_manifest_contract(manifest)))
        for value in (1, 10):
            with self.subTest(value=value):
                manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
                manifest["orchestration"] = {"maxPlanReviewRounds": value}
                self.assertNotIn("plan-review-round-budget-invalid", _codes(validate_plan_manifest_contract(manifest)))

    def test_canonical_fixture_passes(self) -> None:
        result = validate_plan_manifest_contract(json.loads(FIXTURE.read_text(encoding="utf-8")))
        self.assertEqual(result["status"], "PASS")

    def test_marked_a5_plan_requires_closed_task_policies(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        plan_policy = {
            "schemaVersion": "agent-a5-plan-policy.v1",
            "mode": "A5_LIMITED",
            "defaultRequirement": "STRONG_A5",
            "contractDigest": "a" * 64,
        }
        task_policy = {
            "schemaVersion": "agent-a5-limited-policy.v1",
            "mode": "A5_LIMITED",
            "adapterId": "codex",
            "expectationId": "a5:codex",
            "targetVersion": "0.155.1",
            "entrySurface": "ALK_TASK_START",
            "frozenTaskRequirement": "STRONG_A5",
            "boundaryRecordDigest": "b" * 64,
            "strongAdmissionSupported": False,
        }
        task_policy["policyDigest"] = canonical_digest(task_policy)
        manifest["immutableInput"] = plan_policy
        for task in manifest["workstreams"]:
            task["immutableInput"] = task_policy.copy()
        self.assertEqual(validate_plan_manifest_contract(manifest)["status"], "PASS")

        del manifest["workstreams"][0]["immutableInput"]
        self.assertIn("plan-a5-task-policy-missing", _codes(validate_plan_manifest_contract(manifest)))
        manifest["workstreams"][0]["immutableInput"] = task_policy.copy()
        manifest["workstreams"][0]["immutableInput"]["untrusted"] = True
        self.assertIn("plan-a5-task-policy-invalid", _codes(validate_plan_manifest_contract(manifest)))
        manifest["workstreams"][0]["immutableInput"] = task_policy.copy()
        manifest["workstreams"][0]["immutableInput"]["frozenTaskRequirement"] = "NONE"
        manifest["workstreams"][0]["immutableInput"]["policyDigest"] = canonical_digest(
            {key: value for key, value in manifest["workstreams"][0]["immutableInput"].items() if key != "policyDigest"}
        )
        self.assertIn("plan-a5-requirement-downgrade", _codes(validate_plan_manifest_contract(manifest)))

    def test_unmarked_a5_policy_cannot_claim_applicability(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["workstreams"][0]["immutableInput"] = {}
        self.assertIn("plan-a5-policy-without-marker", _codes(validate_plan_manifest_contract(manifest)))

    def test_unknown_top_level_field_is_rejected(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["integrationSeams"] = []
        result = validate_plan_manifest_contract(manifest)
        self.assertIn("plan-manifest-authority-field-unknown", _codes(result))

    def test_unknown_nested_authority_field_is_rejected(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["workstreams"][0]["forbiddenWriteExceptions"] = []
        result = validate_plan_manifest_contract(manifest)
        self.assertIn("plan-manifest-authority-field-unknown", _codes(result))

    def test_authority_bearing_extension_is_rejected(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["extensions"] = {"x-review": {"writes": ["src"]}}
        result = validate_plan_manifest_contract(manifest)
        self.assertIn("plan-manifest-extension-authority", _codes(result))

    def test_package_integrity_cannot_weaken_v2(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["packageIntegrity"]["inventorySource"] = "discovered"
        result = validate_plan_manifest_contract(manifest)
        self.assertIn("plan-manifest-inventory-source-invalid", _codes(result))

    def test_enabled_remediation_requires_two_bounded_attempts(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["orchestration"] = {"remediationMode": "ask", "maxTaskAttempts": 1}
        result = validate_plan_manifest_contract(manifest)
        self.assertIn("plan-remediation-attempt-budget-too-low", _codes(result))

        manifest["orchestration"]["maxTaskAttempts"] = 2
        self.assertEqual(validate_plan_manifest_contract(manifest)["status"], "PASS")

    def test_attempt_budget_rejects_boolean_and_unbounded_values(self) -> None:
        for attempts in (True, 0, 11):
            manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
            manifest["orchestration"] = {"remediationMode": "off", "maxTaskAttempts": attempts}
            result = validate_plan_manifest_contract(manifest)
            self.assertIn("plan-task-attempt-budget-invalid", _codes(result))

    def test_validation_ladder_fields_are_closed(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        command = manifest["validation"]["commands"][0]
        checks = [{"id": "full", "commandDigest": canonical_digest(command)}]
        catalog_body = {"schemaVersion": "agent-validation-check-catalog.v1", "checks": checks}
        manifest["validation"].update(
            {
                "checkCatalog": {**catalog_body, "catalogDigest": canonical_digest(catalog_body)},
                "validationLadderProfile": {"path": "profiles/validation.json", "digest": "1" * 64},
            }
        )

        self.assertEqual(validate_plan_manifest_contract(manifest)["status"], "PASS")
        manifest["validation"]["checkCatalog"]["command"] = command
        self.assertIn("plan-manifest-field-unknown", _codes(validate_plan_manifest_contract(manifest)))

    def test_implementation_audit_policy_is_optional_and_closed(self) -> None:
        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(validate_plan_manifest_contract(manifest)["status"], "PASS")

        manifest["implementationAudit"] = {"required": True, "finalRequired": True}
        self.assertEqual(validate_plan_manifest_contract(manifest)["status"], "PASS")

        manifest["implementationAudit"]["reviewerMaySelfCertify"] = True
        self.assertIn("plan-manifest-field-unknown", _codes(validate_plan_manifest_contract(manifest)))

    def test_implementation_audit_policy_requires_booleans_and_task_audits_for_final(self) -> None:
        for field, code in (
            ("required", "plan-implementation-audit-required-invalid"),
            ("finalRequired", "plan-implementation-audit-final-required-invalid"),
        ):
            with self.subTest(field=field):
                manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
                manifest["implementationAudit"] = {"required": True, "finalRequired": True}
                manifest["implementationAudit"][field] = 1
                self.assertIn(code, _codes(validate_plan_manifest_contract(manifest)))

        manifest = json.loads(FIXTURE.read_text(encoding="utf-8"))
        manifest["implementationAudit"] = {"required": False, "finalRequired": True}
        self.assertIn(
            "plan-implementation-audit-final-without-task",
            _codes(validate_plan_manifest_contract(manifest)),
        )


def _codes(result: dict) -> set[str]:
    return {item["code"] for item in result["blockers"]}


if __name__ == "__main__":
    unittest.main()
