from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from agent_lifecycle.contracts import canonical_bytes, canonical_digest
from agent_lifecycle.contracts.compact_plan_schemas import ORCHESTRATION_FIELDS
from agent_lifecycle.contracts.plan_manifest_schemas import MANIFEST_SCHEMA
from agent_lifecycle.planning.deltas import build_plan_delta, validate_plan_delta


def _manifest(revision: int = 1, description: str = "same") -> dict:
    return {
        "package": {"id": "sample"},
        "planRevision": revision,
        "status": "FROZEN",
        "baseRevision": {"ref": "main", "sha": "a" * 40},
        "specification": {"requirements": [{"id": "R1", "description": description}], "tier": "S1"},
        "workstreams": [{"id": "WS1", "writes": ["src/example.py"], "evidenceIds": ["EV1"]}],
        "acceptance": {"criteria": [{"id": "AC1"}]},
        "validation": {"extraEvidence": ["EV1"]},
        "budgetPolicy": {"modelTokenBudget": 0},
        "securityGates": ["offline"],
        "finalAuditGates": ["review"],
    }


class PlanDeltaTests(unittest.TestCase):
    def test_authority_change_requires_review_and_lock(self) -> None:
        before = _manifest()
        after = _manifest(2, "changed")
        delta = build_plan_delta(before, after)
        self.assertEqual(delta["status"], "PASS")
        self.assertTrue(delta["reviewRequired"])
        self.assertTrue(delta["newLockRequired"])
        self.assertEqual(validate_plan_delta(delta)["status"], "PASS")

    def test_unchanged_authority_does_not_require_review(self) -> None:
        delta = build_plan_delta(_manifest(), _manifest(2))
        self.assertFalse(delta["reviewRequired"])
        self.assertFalse(delta["newLockRequired"])

    def test_output_root_and_attempt_templates_require_review_and_lock(self) -> None:
        before = _manifest()
        before["package"]["artifactRoot"] = "out/r1"
        result, review = "out/{attempt}/result.json", "out/{attempt}/review.json"
        before["workstreams"][0]["artifactPaths"] = {"result": result, "review": review}
        for change in ("root", "swap", "remove", "add"):
            with self.subTest(change=change):
                old = copy.deepcopy(before)
                after = copy.deepcopy(before)
                after["planRevision"] = 2
                if change == "root":
                    after["package"]["artifactRoot"] = "out/r2"
                elif change == "swap":
                    after["workstreams"][0]["artifactPaths"] = {"result": review, "review": result}
                elif change == "add":
                    del old["workstreams"][0]["artifactPaths"]
                else:
                    del after["workstreams"][0]["artifactPaths"]
                delta = build_plan_delta(old, after)
                self.assertEqual(delta["authorityImpact"]["categories"], ["writes"])
                self.assertTrue(delta["reviewRequired"])
                self.assertTrue(delta["newLockRequired"])
                self.assertEqual(validate_plan_delta(delta)["status"], "PASS")

    def test_output_roles_are_stable_and_cannot_mask_an_ordinary_write(self) -> None:
        before = _manifest()
        shared = "out/{attempt}/result.json"
        before["workstreams"] = [
            {"id": task, "writes": [], "artifactPaths": {"result": shared, "review": task + ".json"}}
            for task in ("A", "B")
        ]
        after = copy.deepcopy(before)
        after["planRevision"] = 2
        after["workstreams"].reverse()
        self.assertFalse(build_plan_delta(before, after)["reviewRequired"])
        after["workstreams"][0]["writes"] = [shared]
        delta = build_plan_delta(before, after)
        self.assertEqual([row["id"] for row in delta["changes"]["writes"]["changed"]], [shared])
        self.assertTrue(delta["reviewRequired"])
        self.assertTrue(delta["newLockRequired"])

    def test_evidence_declaration_fields_use_canonical_values(self) -> None:
        for field, old, new in (
            ("artifactPath", "work/r1/check.json", "work/r2/check.json"),
            ("required", True, 1),
            ("source", "task", "validation"),
            ("validation", {"scope": "TASK"}, {"scope": "FINAL"}),
        ):
            with self.subTest(field=field):
                before = _manifest()
                before["acceptance"]["evidence"] = [{"id": "EV1", field: old}]
                after = copy.deepcopy(before)
                after["planRevision"] = 2
                after["acceptance"]["evidence"][0][field] = new
                delta = build_plan_delta(before, after)
                self.assertEqual(delta["status"], "PASS")
                self.assertEqual(delta["authorityImpact"]["categories"], ["evidence"])
                self.assertEqual([entry["id"] for entry in delta["changes"]["evidence"]["changed"]], ["EV1"])

    def test_repeated_planned_links_use_positions_and_shared_command_digest(self) -> None:
        before = _manifest()
        commands = [f"python -m unittest tests.case_{i:04d}" for i in range(400)]
        item = {
            "id": "check",
            "title": "Original wording",
            "validationCommands": commands,
            "acceptanceIds": ["AC1"] * 500 + ["AC2", "AC1"],
            "evidenceIds": ["EV1"] * 500 + ["EV2", "EV1"],
        }
        before["workstreams"][0]["plannedItems"] = [item]
        after = copy.deepcopy(before)
        after["planRevision"] = 2
        revised = after["workstreams"][0]["plannedItems"][0]
        revised["title"] = "Reworded title"
        self.assertEqual(build_plan_delta(before, after)["authorityImpact"]["categories"], [])

        for field in ("acceptanceIds", "evidenceIds"):
            revised[field][-2:] = reversed(revised[field][-2:])
        with patch("agent_lifecycle.planning.deltas.canonical_digest", wraps=canonical_digest) as digest:
            delta = build_plan_delta(before, after)
        self.assertEqual(delta["authorityImpact"]["categories"], ["acceptance", "evidence"])
        self.assertEqual(
            sum(call.args[0] == {"id": "check", "validationCommands": commands} for call in digest.call_args_list), 2
        )
        self.assertLess(
            sum(len(canonical_bytes(call.args[0])) for call in digest.call_args_list), 8 * len(canonical_bytes(before))
        )

    def test_typed_ids_respect_the_native_receipt_byte_limit(self) -> None:
        for identifier, supported in (("", False), ("a" * 128, True), ("я" * 64, True), ("я" * 65, False)):
            with self.subTest(utf8_bytes=len(identifier.encode("utf-8"))):
                before, after = _manifest(), _manifest(2)
                after["acceptance"]["evidence"] = [{"id": identifier, "validation": {"scope": "TASK"}}]
                after["workstreams"][0]["evidenceIds"].append(identifier)
                delta = build_plan_delta(before, after)
                self.assertEqual(delta["status"], "PASS" if supported else "BLOCKED")
                self.assertEqual(
                    delta["blockers"],
                    []
                    if supported
                    else [
                        {"code": "plan-delta-typed-evidence-id-invalid", "side": "after"},
                        {"code": "plan-delta-typed-evidence-route-invalid", "side": "after"},
                    ],
                )
                after["acceptance"]["evidence"][0].pop("validation")
                self.assertEqual(build_plan_delta(before, after)["status"], "PASS")

    def test_description_only_evidence_additions_preserve_typed_id_checks(self) -> None:
        before, after = _manifest(), _manifest(2)
        before["acceptance"]["evidence"] = [{"id": "EV1", "validation": {"scope": "TASK"}}]
        after["acceptance"]["evidence"] = [*before["acceptance"]["evidence"], {"id": "notes", "description": "Notes"}]
        delta = build_plan_delta(before, after)
        self.assertEqual(delta["status"], "PASS")
        self.assertEqual(delta["authorityImpact"]["categories"], [])

        after["acceptance"]["evidence"][-1]["id"] = "EV1"
        delta = build_plan_delta(before, after)
        self.assertEqual(delta["status"], "BLOCKED")
        self.assertEqual(delta["blockers"], [{"code": "plan-delta-typed-evidence-id-invalid", "side": "after"}])

    def test_legacy_omissions_are_empty_and_unknown_ids_are_bounded(self) -> None:
        before = _manifest()
        before["workstreams"][0].pop("evidenceIds")
        after = copy.deepcopy(before)
        after["planRevision"] = 2
        after["workstreams"][0].update(acceptanceIds=[], evidenceIds=[])
        delta = build_plan_delta(before, after)
        self.assertEqual(delta["status"], "PASS")
        self.assertEqual(delta["authorityImpact"]["categories"], [])

        after["workstreams"][0]["plannedItems"] = [
            {"id": "check", "acceptanceIds": [42], "evidenceIds": [None]} for _ in range(200)
        ]
        delta = build_plan_delta(before, after)
        self.assertEqual(delta["status"], "BLOCKED")
        self.assertEqual(
            delta["blockers"],
            [
                {"code": "plan-delta-acceptance-route-invalid", "side": "after"},
                {"code": "plan-delta-evidence-route-invalid", "side": "after"},
            ],
        )

    def assert_budget_changes(self, before: dict, after: dict, *changes: tuple) -> None:
        delta = build_plan_delta(before, after)
        self.assertEqual(delta["status"], "PASS")
        categories = ["budgets"] if changes else []
        self.assertEqual(delta["authorityImpact"]["categories"], categories)
        self.assertEqual(delta["lineage"]["changedCategories"], categories)
        self.assertIs(delta["reviewRequired"], bool(changes))
        self.assertIs(delta["newLockRequired"], bool(changes))
        self.assertEqual(
            delta["changes"]["budgets"],
            {
                "added": [],
                "removed": [],
                "changed": [
                    {"id": key, "beforeDigest": canonical_digest(old), "afterDigest": canonical_digest(new)}
                    for key, old, new in sorted(changes)
                ],
                "changedCount": len(changes),
            },
        )

    def test_compact_orchestration_controls(self) -> None:
        modes = {"startMode": ("plan-only", "manual-after-freeze"), "remediationMode": ("ask", "bounded-auto")}
        for field in sorted(ORCHESTRATION_FIELDS):
            with self.subTest(field=field):
                old, new = modes.get(field, (1, 2))
                before, after = _manifest(), _manifest(2)
                before["orchestration"] = {field: old, "notes": "before"}
                after["orchestration"] = {field: new, "notes": "after"}
                self.assert_budget_changes(before, after, (f"orchestration.{field}", old, new))

    def test_canonical_budget_types_and_legacy_receipt_ids(self) -> None:
        before, after = _manifest(), _manifest(2)
        before["budgetPolicy"] = {
            "modelTokenBudget": {"values": [True, 1], "notes": "retained in legacy digest"},
            "budgets.maxWallSeconds": 10,
            "budgetPolicy.budgets.maxWallSeconds": 11,
        }
        after["budgetPolicy"] = copy.deepcopy(before["budgetPolicy"])
        after["budgetPolicy"]["modelTokenBudget"]["values"] = [1, 1.0]
        after["budgetPolicy"]["budgets.maxWallSeconds"] = 20
        after["budgetPolicy"]["budgetPolicy.budgets.maxWallSeconds"] = 21
        before["budgets"] = {"maxWallSeconds": 7200}
        after["budgets"] = {"maxWallSeconds": 7200.0}
        self.assert_budget_changes(
            before,
            after,
            ("modelTokenBudget", before["budgetPolicy"]["modelTokenBudget"], after["budgetPolicy"]["modelTokenBudget"]),
            ("budgetPolicy.budgets.maxWallSeconds", 10, 20),
            ("budgetPolicy.budgetPolicy.budgets.maxWallSeconds", 11, 21),
            ("budgets.maxWallSeconds", 7200, 7200.0),
        )

    def test_legacy_budget_aliases_use_manifest_locations(self) -> None:
        before, after = _manifest(), _manifest(2)
        for manifest, limit in ((before, 10), (after, 11)):
            manifest["budgetTargets"] = {"maxWallSeconds": limit}
            manifest["resourceBudgets"] = [{"maxInvocations": limit}]
            manifest["contextBudget"] = limit
            manifest["smallContext"] = {"targetTokens": limit}
            manifest["validation"].update(
                budgetPolicy={"maxInvocations": limit},
                budgetTargets=[{"maxWallSeconds": limit}],
                contextLimits={"targetTokens": limit},
            )
        self.assert_budget_changes(
            before,
            after,
            ("budgetTargets.maxWallSeconds", 10, 11),
            ("resourceBudgets", [{"maxInvocations": 10}], [{"maxInvocations": 11}]),
            ("contextBudget", 10, 11),
            ("smallContext.targetTokens", 10, 11),
            ("validation.budgetPolicy.maxInvocations", 10, 11),
            ("validation.budgetTargets", [{"maxWallSeconds": 10}], [{"maxWallSeconds": 11}]),
            ("validation.contextLimits.targetTokens", 10, 11),
        )

    def test_budget_array_documentation_is_ignored_and_meaningful_order_is_preserved(self) -> None:
        limits = [{"task": "A", "maxInvocations": 1}, {"task": "B", "maxInvocations": 2}]
        for section in ("budgets", "resourceBudgets"):
            with self.subTest(section=section):
                before = _manifest()
                if section == "budgets":
                    before["schemaVersion"] = MANIFEST_SCHEMA
                    before[section] = {"perTask": copy.deepcopy(limits)}
                    receipt_id = "budgets.perTask"
                else:
                    before[section] = copy.deepcopy(limits)
                    receipt_id = "resourceBudgets"
                after = copy.deepcopy(before)
                after["planRevision"] = 2
                entries = after[section]["perTask"] if section == "budgets" else after[section]
                entries[0]["description"] = "Limit for task A"
                entries.insert(1, {"description": "Notes on the existing limits"})
                self.assert_budget_changes(before, after)
                entries.reverse()
                self.assert_budget_changes(before, after, (receipt_id, limits, limits[::-1]))

    def test_new_documentation_only_budget_containers_are_ignored(self) -> None:
        for section in ("budgets", "contextLimits", "resourceBudgets"):
            for existing in ({}, {"perTask": []}):
                with self.subTest(section=section, existing=existing):
                    before, after = _manifest(), _manifest(2)
                    before[section] = existing
                    after[section] = {
                        "perTask": [{"details": {"description": "Notes about task limits"}}],
                        "perRun": {"description": "Notes about the run limit"},
                    }
                    self.assert_budget_changes(before, after)

    def test_documentation_in_empty_array_entries_is_ignored(self) -> None:
        before, after = _manifest(), _manifest(2)
        limit = {"maxInvocations": 2}
        notes = {"description": "Notes about the task limits"}
        before["budgets"] = {"perTask": [{}, [], limit]}
        after["budgets"] = {"perTask": [notes, [notes], limit]}
        before["resourceBudgets"] = [{}, [], limit]
        after["resourceBudgets"] = [notes, [notes], limit]
        self.assert_budget_changes(before, after)

    def test_checkpoint_events_keep_their_declared_order(self) -> None:
        before, after = _manifest(), _manifest(2)
        old, new = ["task-accepted", "run-blocked"], ["run-blocked", "task-accepted"]
        before["contextCheckpointPolicy"] = {"milestoneEvents": old}
        after["contextCheckpointPolicy"] = {"milestoneEvents": new}
        self.assert_budget_changes(before, after, ("contextCheckpointPolicy.milestoneEvents", old, new))

    def test_delta_is_read_only(self) -> None:
        before = _manifest()
        after = copy.deepcopy(before)
        after["planRevision"] = 2
        build_plan_delta(before, after)
        self.assertEqual(before["planRevision"], 1)


if __name__ == "__main__":
    unittest.main()
