from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_lifecycle.contracts import LifecycleError  # noqa: E402
from agent_lifecycle.model_routing import (  # noqa: E402
    validate_host_model_profile,
    validate_model_routing_profile,
)
from agent_lifecycle.model_routing.profiles import require_model_id  # noqa: E402


class ModelRoutingProfileTests(unittest.TestCase):
    def test_model_ids_reject_argv_injection_shapes(self) -> None:
        # ARG-01: ids reach host CLIs as one argv element after "--model".
        for model_id in ("gpt-4.1", "zai-coding-plan/glm-5.4#high", "a" * 128, "ollama/llama3:8b@Q4_K_M"):
            with self.subTest(model_id=model_id):
                self.assertEqual(require_model_id(model_id), model_id)
        for model_id in (
            "-rf",
            "--config=x",
            "gpt 4.1",
            "gpt-4.1;id",
            "$(id)",
            "gpt-4.1\n",
            "",
            "a" * 200,
            "<codex-host-local budget model>",
        ):
            with self.subTest(model_id=model_id), self.assertRaises(LifecycleError) as raised:
                require_model_id(model_id)
            self.assertEqual(raised.exception.code, "invalid-model-id")
            self.assertIn("remove leading dashes", raised.exception.message)

    def test_host_profile_binding_rejects_invalid_provider_model(self) -> None:
        profile = _host_profile()
        profile["bindings"]["standard-code"]["providerModel"] = "standard --config=evil"
        with self.assertRaises(LifecycleError) as raised:
            validate_host_model_profile(profile)
        self.assertEqual(raised.exception.code, "invalid-model-id")
        self.assertEqual(raised.exception.details, {"field": "providerModel"})

    def test_host_profile_binding_keeps_bundled_placeholder_shape_only(self) -> None:
        # Bundled profiles/hosts/*.v1.json ship "<host-local-...>" placeholders (see
        # test_bundled_host_model_selection_profiles_validate); only that narrow shape is tolerated.
        profile = _host_profile()
        profile["bindings"]["standard-code"]["providerModel"] = "<codex-host-local-standard-code-model>"
        self.assertIn("providerModelHash", validate_host_model_profile(profile)["bindings"]["standard-code"])
        profile["bindings"]["standard-code"]["providerModel"] = "<x; id>"
        with self.assertRaises(LifecycleError) as raised:
            validate_host_model_profile(profile)
        self.assertEqual(raised.exception.code, "invalid-model-id")

    def test_host_profile_binding_gates_variant_and_provider_that_reach_argv(self) -> None:
        # F-1: optional "variant" (--fallback-model) and "provider" (--provider) are model overrides too.
        for field in ("variant", "provider"):
            profile = _host_profile()
            profile["bindings"]["standard-code"][field] = "host-specific-value"
            self.assertIn("standard-code", validate_host_model_profile(profile)["bindings"])
            for value in ("--config=evil", "evil value", "evil;id", "", "x" * 129, {"name": "evil"}):
                profile["bindings"]["standard-code"][field] = value
                with self.subTest(field=field, value=value), self.assertRaises(LifecycleError) as raised:
                    validate_host_model_profile(profile)
                self.assertEqual(raised.exception.code, "invalid-model-id")
                self.assertEqual(raised.exception.details, {"field": field})
    def test_bundled_routing_profile_validates(self) -> None:
        profile = _load(ROOT / "profiles/model-routing-profile.v1.json")
        result = validate_model_routing_profile(profile)
        self.assertEqual(result["schemaVersion"], "agent-lifecycle-model-routing-profile-validation.v1")
        self.assertIn("local-strong-review", result["classes"])
        self.assertIn("final-audit", result["criticalReviewPhases"])
        self.assertTrue(result["progressiveEscalation"])

    def test_host_profile_validation_redacts_provider_model(self) -> None:
        result = validate_host_model_profile(_host_profile())
        self.assertEqual(result["schemaVersion"], "agent-lifecycle-host-model-profile-validation.v1")
        self.assertEqual(result["host"], "local-host")
        self.assertIn("local-strong-review", result["classes"])
        self.assertIn("providerModelHash", result["bindings"]["standard-code"])
        self.assertNotIn("host-specific-standard", json.dumps(result))
        self.assertNotIn("host-specific-local-review", json.dumps(result))

    def test_host_model_selection_profile_validation_redacts_provider_model(self) -> None:
        # NEG-R04-01 Raw Provider Model In Portable Artifact
        profile = _host_profile()
        profile["schemaVersion"] = "agent-host-model-selection-profile.v1"
        profile["budgetModeDefault"] = "subscription"
        profile["fallbackPolicies"] = {
            "standard-code": ["strong-reasoning"],
            "strong-reasoning": ["specialist-review"],
        }
        profile["redactionPolicy"] = {"providerModel": "hash", "provider": "omit", "variant": "omit"}
        result = validate_host_model_profile(profile)
        self.assertEqual(result["profileSchemaVersion"], "agent-host-model-selection-profile.v1")
        self.assertEqual(result["budgetModeDefault"], "subscription")
        self.assertIn("providerModelHash", result["bindings"]["local-strong-review"])
        self.assertNotIn("host-specific-local-review", json.dumps(result))

    def test_host_model_selection_profile_rejects_unknown_fallback(self) -> None:
        profile = _host_profile()
        profile["schemaVersion"] = "agent-host-model-selection-profile.v1"
        profile["budgetModeDefault"] = "subscription"
        profile["fallbackPolicies"] = {"standard-code": ["provider-specific"]}
        profile["redactionPolicy"] = {"providerModel": "hash"}
        with self.assertRaises(LifecycleError):
            validate_host_model_profile(profile)

    def test_bundled_host_model_selection_profiles_validate(self) -> None:
        for path in sorted((ROOT / "profiles/hosts").glob("*.v1.json")):
            with self.subTest(path=path.name):
                result = validate_host_model_profile(_load(path))
                self.assertEqual(result["profileSchemaVersion"], "agent-host-model-selection-profile.v1")
                self.assertNotIn("<host-local", json.dumps(result))

    def test_host_profile_rejects_unknown_class(self) -> None:
        profile = _host_profile()
        profile["bindings"]["provider-model-name"] = profile["bindings"]["standard-code"]
        with self.assertRaises(LifecycleError):
            validate_host_model_profile(profile)


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _host_profile() -> dict:
    return {
        "schemaVersion": "agent-lifecycle-host-model-profile.v1",
        "host": "local-host",
        "profileId": "test-host-profile",
        "bindings": {
            "standard-code": {
                "providerModel": "host-specific-standard",
                "contextWindow": "32k",
                "capabilities": ["text", "json", "tool-use", "code-edit"],
                "jsonReliability": "strict",
                "toolUse": "supported",
                "allowedForTiers": ["S0", "S1"],
                "allowedForPhases": ["task-implementation"],
                "usageAccounting": "host-attested",
                "dataPolicy": "local-only",
                "calibrationStatus": "PASSED",
            },
            "local-strong-review": {
                "providerModel": "host-specific-local-review",
                "contextWindow": "32k",
                "capabilities": ["text", "json", "tool-use", "deep-review"],
                "jsonReliability": "strict",
                "toolUse": "supported",
                "allowedForTiers": ["S1", "S2"],
                "allowedForPhases": ["final-audit", "security-review", "performance-review", "independent-review"],
                "usageAccounting": "host-attested",
                "dataPolicy": "local-only",
                "calibrationStatus": "PASSED",
                "reviewStrategy": "large-context-or-sliced-review",
            },
        },
    }


if __name__ == "__main__":
    unittest.main()
