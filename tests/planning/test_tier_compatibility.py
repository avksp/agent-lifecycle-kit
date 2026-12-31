"""Current S-tier authority cannot opt into future T semantics by changing a label."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.freeze import verify_plan_lock
from agent_lifecycle.planning.compact_packages import build_plan_package_profiles
from agent_lifecycle.planning.completeness import (
    build_plan_completeness_profile,
    validate_plan_completeness,
    validate_plan_completeness_profile,
)
from agent_lifecycle.planning.tiering import resolve_sdd_tier
from agent_lifecycle.policy.risk_execution import resolve_risk_tier, validate_risk_execution_policy
from agent_lifecycle.project.merge import build_effective_project_profile
from agent_lifecycle.workflow.risk_execution_gate import validate_task_risk_profile
from tests.cli.test_plan_lock_commands import _run_lock_create, _write_reviewed_package
from tests.planning.test_compact_packages import _compile, _source
from tests.project.test_profile import _profile
from tests.workflow.test_risk_execution_gate import _risk_profile

ROOT = Path(__file__).resolve().parents[2]


class TierCompatibilityTests(unittest.TestCase):
    def test_legacy_s0_keeps_review_and_lock_without_rewriting_inputs(self):
        manifest = _compile(_source())
        self.assertIs(manifest["planReview"]["required"], True)
        self.assertIs(manifest["implementationAudit"]["finalRequired"], True)
        manifest.pop("packageIntegrity")
        manifest["status"] = "FROZEN"
        lock = {
            "schemaVersion": "agent-plan-lock.v1",
            "planRevision": manifest["planRevision"],
            "manifestHash": canonical_digest(manifest),
        }
        before = canonical_digest([manifest, lock])
        self.assertEqual(verify_plan_lock(manifest, lock)["manifestHash"], lock["manifestHash"])
        self.assertEqual(canonical_digest([manifest, lock]), before)
        self.assertEqual(resolve_sdd_tier(manifest["specification"]["tierResolutionRequest"])["tier"], "S0")
        self.assertEqual(resolve_risk_tier("S0", "auto"), "S0")
        profile = next(item for item in build_plan_package_profiles()["profiles"] if item["tier"] == "S0")
        for key in ("independentReviewRequired", "reviewedLockRequired", "taskAndFinalAuditRequired"):
            self.assertIs(profile[key], True)
        for field in ("policy_version", "policyVersion", "tier"):
            with self.subTest(field=field), self.assertRaises(LifecycleError):
                verify_plan_lock(manifest, {**lock, field: "T0" if field == "tier" else 3})

    def test_s0_reviewed_lock_requires_independence(self):
        for independent in (False, True):
            with self.subTest(independent=independent), TemporaryDirectory() as tmp:
                root = Path(tmp)
                plan, review = _write_reviewed_package(root, independent=independent)
                manifest = json.loads((root / plan).read_bytes())
                manifest["specification"]["tier"] = "S0"
                report = json.loads((root / review).read_bytes())
                report["reviewedPlanHash"] = canonical_digest(manifest)
                (root / plan).write_text(json.dumps(manifest), encoding="utf-8")
                (root / review).write_text(json.dumps(report), encoding="utf-8")
                code, payload = _run_lock_create(root, plan, review)
                self.assertEqual(code, 0 if independent else 2, payload)
                lock_path = (root / plan).with_name("plan.lock.json")
                self.assertEqual(lock_path.exists(), independent)
                if not independent:
                    self.assertEqual(payload["code"], "review-not-independent")
                else:
                    lock = json.loads(lock_path.read_bytes())
                    self.assertEqual(verify_plan_lock(manifest, lock)["lockSchemaVersion"], "agent-plan-lock.v2")
                    with self.assertRaises(LifecycleError):
                        verify_plan_lock(manifest, {**lock, "policy_version": 3})

    def test_tier_maps_cannot_declare_policy_versions(self):
        risk = json.loads((ROOT / "profiles/risk-execution-policy.v1.json").read_bytes())
        risk["tiers"]["policy_version"] = 3
        self.assertEqual(validate_risk_execution_policy(risk)["status"], "FAIL")
        plan = build_plan_completeness_profile()
        plan.pop("profileDigest")
        plan["profiles"]["policyVersion"] = 3
        plan["profileDigest"] = canonical_digest(plan)
        self.assertEqual(validate_plan_completeness_profile(plan)["status"], "FAIL")

    def test_direct_and_nested_requests_apply_the_same_tier_map_rules(self):
        for fields in (
            {"tiers": {"T0": {}}},
            {"profiles": {"S0": {"policyVersion": 3}}},
            {"tierResolution": {"rules": {"T1": {}}}},
        ):
            plan = _compile(_source())
            plan.pop("packageIntegrity")
            plan["status"] = "FROZEN"
            request = plan["specification"]["tierResolutionRequest"]
            request.update(fields)
            lock = {
                "schemaVersion": "agent-plan-lock.v1",
                "planRevision": plan["planRevision"],
                "manifestHash": canonical_digest(plan),
            }
            with self.subTest(fields=fields, consumer="resolution"):
                with self.assertRaises(LifecycleError) as direct:
                    resolve_sdd_tier(request)
                self.assertEqual(direct.exception.code, "tier-policy-unsupported")
            with self.subTest(fields=fields, consumer="completeness"):
                blockers = validate_plan_completeness(plan)["blockers"]
                self.assertIn("tier-policy-unsupported", {item["code"] for item in blockers})
            with self.subTest(fields=fields, consumer="lock"):
                with self.assertRaises(LifecycleError) as nested:
                    verify_plan_lock(plan, lock)
                self.assertEqual(nested.exception.code, "tier-policy-unsupported")

    def test_mixed_profiles_refuse_even_with_current_digest(self):
        for marker in ({"policy_version": 3}, {"policyVersion": 3}, {"policy_version": None}, {}):
            risk = json.loads((ROOT / "profiles/risk-execution-policy.v1.json").read_bytes())
            plan = build_plan_completeness_profile()
            plan.pop("profileDigest")
            for data, key in ((risk, "tiers"), (plan, "profiles")):
                data.update(marker)
                if not marker:
                    data[key]["T0"] = data[key]["S0"]
            plan["profileDigest"] = canonical_digest(plan)
            with self.subTest(marker=marker):
                self.assertEqual(validate_plan_completeness_profile(plan)["status"], "FAIL")
                self.assertEqual(validate_risk_execution_policy(risk)["status"], "FAIL")

    def test_policy_markers_are_scoped_to_tier_inputs(self):
        plan = _compile(_source())
        plan["extensions"] = {"example": {"policyVersion": 3, "tier": "T0"}}
        self.assertEqual(validate_plan_completeness(plan)["status"], "PASS")
        plan["specification"]["tierResolutionRequest"]["policy_version"] = 3
        self.assertEqual(validate_plan_completeness(plan)["status"], "FAIL")
        request = plan["specification"]["tierResolutionRequest"]
        request.pop("policy_version")
        request["schemaVersion"] = "agent-sdd-tier-resolution-request.v3"
        self.assertEqual(validate_plan_completeness(plan)["status"], "FAIL")
        risk = json.loads((ROOT / "profiles/risk-execution-policy.v1.json").read_bytes())
        risk["tiers"]["S0"]["policyVersion"] = 3
        self.assertEqual(validate_risk_execution_policy(risk)["status"], "FAIL")

    def test_plan_consumers_reject_mixed_authority(self):
        for changes in (
            {"tierResolution": {"rules": {"T0": "example"}}},
            {"tierResolution": {"tier": "T0"}},
            {"policy_version": 3},
            {"tier": "T1"},
        ):
            plan = {**_compile(_source()), **changes, "status": "FROZEN"}
            with self.subTest(changes=changes):
                self.assertIn(
                    "tier-policy-unsupported", {b["code"] for b in validate_plan_completeness(plan)["blockers"]}
                )
                with self.assertRaises(LifecycleError) as caught:
                    build_effective_project_profile(
                        _profile(), plan=plan, lock={"manifestHash": canonical_digest(plan)}
                    )
                self.assertEqual(caught.exception.code, "tier-policy-unsupported")

    def test_request_and_rehashed_execution_profile_reject_policy_switch(self):
        request = _compile(_source())["specification"]["tierResolutionRequest"]
        with self.assertRaises(LifecycleError):
            resolve_sdd_tier({**request, "policy_version": 3})
        with self.assertRaises(LifecycleError):
            resolve_sdd_tier({**request, "schemaVersion": "agent-sdd-tier-resolution-request.v3"})
        for key, digest in (("", ""), ("modelRoute", "decisionDigest"), ("qualityFloorDecision", "floorDigest")):
            profile = _risk_profile(operation_id="op")
            profile.pop("profileDigest")
            selected = profile[key] if key else profile
            selected["policyVersion"] = 3
            if key:
                selected.pop(digest)
                selected[digest] = canonical_digest(selected)
            profile["profileDigest"] = canonical_digest(profile)
            with self.subTest(key=key):
                with self.assertRaises(LifecycleError) as caught:
                    validate_task_risk_profile(
                        profile,
                        {"id": profile["taskId"]},
                        profile,
                        operation_id="op",
                        source_revision=profile["sourceRevision"],
                    )
                self.assertEqual(caught.exception.code, "tier-policy-unsupported")
