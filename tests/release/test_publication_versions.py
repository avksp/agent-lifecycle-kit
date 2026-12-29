from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS_RELEASE = ROOT / "tools" / "release"
sys.path.insert(0, str(TOOLS_RELEASE))

from publication_contract import (  # noqa: E402
    accounting_fixture_path,
    build_publication_manifest,
    validate_publication_tree,
)

TARGET_VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
TARGET_REF = f"v{TARGET_VERSION}"
RELEASE_IMPACT_PATH = "src/agent_lifecycle/data/plugin-updates/release-impact.v1.json"


class PublicationVersionTests(unittest.TestCase):
    def test_operator_signature_release_exports_optional_contracts_with_default_off(self):
        from agent_lifecycle.contracts.schemas import get_schema

        self.assertEqual(get_schema("agent-workflow-state.v7")["$id"], "agent-workflow-state.v7")
        self.assertIn("operatorSignatureAuthority", get_schema("agent-workflow-state.v7")["required"])
        policy = get_schema("agent-operator-signature-policy.v1")
        self.assertEqual(policy["anyOf"][0]["properties"]["mode"], {"const": "off"})
        request = get_schema("agent-operator-signature-request.v1")
        self.assertEqual(request["properties"]["nativePermissionGranted"], {"const": False})

    def test_plugin_update_descriptor_matches_release_and_is_packaged(self) -> None:
        from agent_lifecycle.contracts.plugin_update_validation import validate_release_impact

        descriptor = json.loads((ROOT / RELEASE_IMPACT_PATH).read_bytes())
        validate_release_impact(descriptor)
        self.assertEqual(descriptor["version"], TARGET_VERSION)
        self.assertIsNone(descriptor["sourceCommit"])
        self.assertTrue(descriptor["exclusions"])
        self.assertEqual(
            set(descriptor["domains"]),
            {"schema", "cli", "path", "profile", "host", "quality", "review", "evidence", "authority"},
        )
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())
        patterns = project["tool"]["setuptools"]["package-data"]["agent_lifecycle"]
        self.assertIn("data/plugin-updates/*.json", patterns)

    def test_current_consumer_version_is_required_by_publication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            path = root / "tests/cli/fixtures/external-consumer-cases.json"
            self.assertEqual(
                validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)["status"],
                "PASS",
            )
            for versions in ([], ["0.0.1"], TARGET_VERSION, [TARGET_VERSION, None]):
                with self.subTest(versions=versions):
                    _write_json(path, {"testedVersions": versions})
                    report = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)
                    row = next(c for c in report["checks"] if c["id"] == "external-consumer-tested-version")
                    self.assertEqual(report["status"], "FAIL")
                    self.assertEqual(row["status"], "FAIL")

    def test_external_integration_shipment_and_authority_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["external-ai-sdlc-cli-integration"]
        self.assertEqual(feature["caseCount"], 8)
        self.assertEqual(feature["fixtureBoundary"], "UNIT_ONLY")
        self.assertTrue(feature["wheelFullGuidesBundled"])
        self.assertTrue(feature["existingPublicCliOnly"])
        for field in (
            "portablePluginFullGuidesBundled",
            "unknownContractMutationAllowed",
            "arbitraryHostExactlyOnceClaimed",
            "liveHostQualificationClaimed",
            "newRuntimeApi",
            "taskManagerRequired",
            "missingTelemetryIsZero",
        ):
            self.assertFalse(feature[field], field)
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        data_files = project["tool"]["setuptools"]["data-files"]
        resource_root = feature["installedResourceRoot"]
        self.assertEqual(data_files[f"{resource_root}/en"], [feature["englishPath"]])
        self.assertEqual(data_files[f"{resource_root}/ru"], [feature["russianPath"]])
        self.assertEqual(data_files[resource_root], [feature["caseInventoryPath"]])

    def test_windows315_accounting_git_backend_keeps_other_ci_routes_default(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["windows315-accounting-git-backend"]
        self.assertEqual(feature["timedPythonVersions"], ["3.15"])
        self.assertEqual(feature["qualifiedOs"], "Windows")
        self.assertEqual(feature["normalCiCellCount"], 15)
        self.assertTrue(feature["otherCellsUseDefaultGit"])
        self.assertTrue(feature["normalInstallationsUseDefaultGit"])
        self.assertFalse(feature["wholeTreeResourceClaimed"])
        self.assertFalse(feature["universalSpeedupPromised"])
        self.assertFalse(feature["runtimeDependenciesAdded"])
        self.assertEqual((feature["fullSamples"], feature["originalCasesPerSample"]), (6, 78))
        # PR-0.2a moved the Windows 3.15 accounting Git steps verbatim from ci.yml to the full matrix.
        workflow = (ROOT / ".github/workflows/matrix.yml").read_text(encoding="utf-8")
        start = workflow.index("      - name: Select verified accounting Git backend")
        end = workflow.index("      - name: Require Node projection", start)
        selection = workflow[start:end]
        self.assertIn("if: matrix.os == 'windows-latest' && matrix.python == '3.15'", selection)
        self.assertIn('stream.write("ALK_ACCOUNTING_GIT_EXECUTABLE="', selection)
        self.assertEqual(workflow.count('stream.write("ALK_ACCOUNTING_GIT_EXECUTABLE="'), 1)
        self.assertIn('python: ["3.11", "3.12", "3.13", "3.14", "3.15"]', workflow)
        self.assertIn("Verify accounting Git backend and PATH after tests", workflow)
        for field in ("pathSha256", "wrapperVersion", "backendVersion"):
            self.assertIn(field, selection)

    def test_skill_instruction_publication_preserves_scope_and_honest_claims(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}[
            "bounded-skill-instructions-and-resources"
        ]
        self.assertEqual(feature["skillCount"], 10)
        self.assertEqual(feature["routerContractCount"], 7)
        self.assertEqual(feature["standaloneProcedureCount"], 3)
        self.assertEqual(feature["requiredDocumentCount"], 19)
        self.assertEqual(feature["readingCaseCount"], 8)
        for key in (
            "wholeLifecycleContractsRequired",
            "boundedCriticalClauseChecks",
            "sourcePackageArchiveParityRequired",
            "skillRootRelativeResources",
        ):
            self.assertTrue(feature[key], key)
        for key in (
            "generalSemanticEquivalenceClaimed",
            "hostEnforcementClaimed",
            "steCertificationClaimed",
            "tokenSavingsClaimed",
            "newAuditStage",
        ):
            self.assertFalse(feature[key], key)

    def test_performance_publication_preserves_measured_scope_and_bounds(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}[
            "bounded-lifecycle-performance-baseline"
        ]
        policy = json.loads((ROOT / "policy/performance-budgets.json").read_bytes())
        self.assertEqual(feature["operations"], policy["operations"])
        self.assertEqual(feature["status"], "ADVISORY")
        self.assertEqual(feature["maxSamplesPerCase"], 7)
        self.assertEqual(feature["maxWarmupSamples"], 2)
        self.assertEqual(feature["maxCommandWallSeconds"], 120)
        self.assertEqual(feature["maxTotalWallSeconds"], 600)
        for field in (
            "repositoryCheckoutRequired",
            "sourceIdentityIncludesWorktreeFiles",
            "guardedDescriptorReadsRequired",
            "setupAndOperationTimingsSeparated",
            "readOnlyFixtures",
        ):
            self.assertTrue(feature[field], field)
        for field in (
            "universalSpeedupPromised",
            "wholeHostAuthorityClaimed",
            "missingTelemetryIsZero",
        ):
            self.assertFalse(feature[field], field)

    def test_architecture_publication_keeps_capability_and_proof_limits(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["bounded-architecture-and-python315"]
        for field in (
            "modernStoragePolicyChanged",
            "newRuntimeDependencies",
            "wholeHostAuthorityClaimed",
            "allArchitectureDebtEliminated",
        ):
            self.assertFalse(feature[field], field)
        self.assertTrue(feature["python315FullPlatformProofRequired"])
        self.assertEqual(feature["narrowFinancialPort"], "_FinancialTransactionPort")
        self.assertEqual(feature["productionAdmissionSeconds"], 1)
        self.assertEqual(feature["fixtureSharedSeconds"], 10)
        self.assertEqual(feature["publishingPython"], "3.14")

    def test_compact_authoring_publication_keeps_future_authority_and_honest_metrics(self):
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["tier-proportional-plan-packages"]
        for field in (
            "authoringDraftOnly",
            "explicitChecklistCompletionRequired",
            "independentReviewRequired",
            "reviewedLockRequired",
            "fullS2Preserved",
        ):
            self.assertTrue(feature[field], field)
        for field in (
            "modelCallsStarted",
            "automaticAuthorization",
            "typedProducerGuaranteesSupported",
            "modelSavingsMeasured",
        ):
            self.assertFalse(feature[field], field)

    def test_plan_review_publication_preserves_approval_and_cost_boundaries(self):
        manifest = build_publication_manifest(
            target_version=TARGET_VERSION,
            target_ref=TARGET_REF,
        )
        feature = {x["id"]: x for x in manifest["documentedFeatures"]}["conservative-delta-plan-review"]
        self.assertEqual(feature["status"], "OPTIONAL")
        self.assertTrue(feature["fullReviewDefault"])
        self.assertTrue(feature["currentIndependentApplicabilityRequired"])
        for flag in (
            "modelCallsStarted",
            "partialReviewIsFull",
            "automaticFullRerun",
            "modelSavingsMeasured",
        ):
            self.assertFalse(feature[flag], flag)

    def test_current_accounting_fixture_keeps_unavailable_telemetry(self) -> None:
        from agent_lifecycle.metrics.release_accounting import validate_release_accounting

        path = ROOT / accounting_fixture_path(TARGET_VERSION)
        accounting = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(accounting["releaseId"], TARGET_VERSION)
        self.assertEqual(validate_release_accounting(accounting)["status"], "PASS")
        self.assertFalse(accounting["productionPromotionClaimed"])
        self.assertFalse(accounting["liveCallsStarted"])
        self.assertEqual(
            {entry["view"] for entry in accounting["entries"]},
            {"alkProcess", "implementation", "audit", "postAuditRemediation"},
        )
        for entry in accounting["entries"]:
            self.assertEqual(entry["metrics"]["tokens"]["status"], "UNAVAILABLE")
            self.assertIsNone(entry["metrics"]["tokens"]["value"])
            for key in ("modelInputTokens", "modelOutputTokens", "modelCachedInputTokens"):
                self.assertEqual(entry["workflowMetrics"][key]["status"], "UNAVAILABLE")
                self.assertIsNone(entry["workflowMetrics"][key]["value"])
            for metrics in (entry["metrics"], entry["workflowMetrics"]):
                for metric in metrics.values():
                    if metric["status"] == "UNAVAILABLE":
                        self.assertIsNone(metric["value"])
        # This release fixture contains four whole-host UNKNOWN scopes. Known
        # command receipts remain in the scoped work ledger; do not relabel
        # them as complete task steps or elapsed time, or reuse prior data.
        for key in ("steps", "elapsedWallMs"):
            self.assertEqual("UNAVAILABLE", accounting["totals"]["metrics"][key]["status"])
            self.assertIsNone(accounting["totals"]["metrics"][key]["value"])
        self.assertEqual(
            {"status": "UNAVAILABLE", "value": None},
            accounting["workflowEconomics"]["enclosingElapsedWall"],
        )

    def test_fixture_selection_is_target_specific_and_does_not_mutate_previous_manifests(self):
        paths = []
        for version in ("2.23.0", "2.24.0", "2.23.0"):
            manifest = build_publication_manifest(target_version=version, target_ref=f"v{version}")
            paths.append(next(row["path"] for row in manifest["entries"] if row["id"] == "release-accounting-fixture"))
        self.assertEqual(
            [
                "tests/metrics/fixtures/release-2-23-accounting.json",
                "tests/metrics/fixtures/release-2-24-accounting.json",
                "tests/metrics/fixtures/release-2-23-accounting.json",
            ],
            paths,
        )
        for invalid in ("../2.24.0", "2.24", "v2.24.0", "2.24.0/other"):
            with self.subTest(version=invalid), self.assertRaises(ValueError):
                accounting_fixture_path(invalid)

    def test_current_fixture_missing_refuses_despite_preserved_previous_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version="2.24.0", ref="v2.24.0")
            old = root / "tests/metrics/fixtures/release-2-23-accounting.json"
            old.write_bytes((ROOT / "tests/metrics/fixtures/release-2-23-accounting.json").read_bytes())
            original = old.read_bytes()
            current = root / "tests/metrics/fixtures/release-2-24-accounting.json"
            self.assertEqual(
                "PASS", validate_publication_tree(root=root, target_version="2.24.0", target_ref="v2.24.0")["status"]
            )
            current.unlink()
            result = validate_publication_tree(root=root, target_version="2.24.0", target_ref="v2.24.0")
            self.assertEqual("FAIL", result["status"])
            self.assertIn("release-accounting-fixture", {row["entryId"] for row in result["blockers"]})
            self.assertEqual(original, old.read_bytes())

    def test_historical_fixture_remains_valid_under_its_own_target(self):
        from agent_lifecycle.metrics.release_accounting import validate_release_accounting

        historical = ROOT / "tests/metrics/fixtures/release-2-23-accounting.json"
        original = historical.read_bytes()
        accounting = json.loads(original)
        self.assertEqual("2.23.0", accounting["releaseId"])
        self.assertEqual("PASS", validate_release_accounting(accounting)["status"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version="2.23.0", ref="v2.23.0")
            (root / accounting_fixture_path("2.23.0")).write_bytes(original)
            self.assertEqual(
                "PASS", validate_publication_tree(root=root, target_version="2.23.0", target_ref="v2.23.0")["status"]
            )
        self.assertEqual(original, historical.read_bytes())

    def test_source_native_accounting_manifest_retains_scope_limits(self):
        manifest = build_publication_manifest(
            target_version=TARGET_VERSION,
            target_ref=TARGET_REF,
        )
        feature = {v["id"]: v for v in manifest["documentedFeatures"]}["source-native-workflow-accounting"]
        self.assertFalse(feature["missingTelemetryIsZero"])
        self.assertFalse(feature["wholeHostEnforcementClaimed"])
        self.assertFalse(feature["automaticOptimizationActivation"])
        self.assertFalse(feature["recoveryStartsGeneration"])

    def test_publication_manifest_records_field_shapes_and_last_policy(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        self.assertEqual(manifest["schemaVersion"], "agent-publication-manifest.v1")
        self.assertFalse(manifest["productionPromotionClaimed"])
        field_forms = {entry["fieldForm"] for entry in manifest["entries"]}
        self.assertEqual(
            field_forms,
            {
                "version",
                "source.ref",
                "package.pin",
                "changelog.version",
                "docs.version",
                "accounting.release",
            },
        )
        self.assertFalse(manifest["lastChannelPolicy"]["pluginVersionMayBeFloating"])
        self.assertEqual(manifest["lastChannelPolicy"]["allowedFloatingRef"], "source-ref-only")

    def test_publication_manifest_exposes_optional_domain_language(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        features = {item["id"]: item for item in manifest["documentedFeatures"]}
        self.assertEqual(features["optional-project-domain-language"]["status"], "OPTIONAL")
        self.assertFalse(features["optional-project-domain-language"]["automaticRename"])

    def test_publication_manifest_exposes_optional_multi_run_view(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        features = {item["id"]: item for item in manifest["documentedFeatures"]}
        self.assertTrue(features["optional-multi-run-attention-view"]["readOnly"])
        self.assertFalse(features["optional-multi-run-attention-view"]["automaticOverlapResolution"])

    def test_publication_manifest_exposes_security_analysis_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["optional-security-analysis-profile"]
        self.assertEqual(feature["status"], "OPTIONAL")
        self.assertTrue(feature["readOnlyByDefault"])
        self.assertTrue(feature["independentHighSeverityVerification"])
        self.assertFalse(feature["automaticExecution"])

    def test_publication_manifest_exposes_workflow_evidence_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["workflow-evidence-validation"]
        self.assertEqual(feature["status"], "REQUIRED")
        self.assertTrue(feature["workerIdentityRequired"])
        self.assertTrue(feature["reviewIdRequired"])
        self.assertFalse(feature["historicalEvidenceRewritten"])

    def test_publication_manifest_exposes_bounded_external_tool_jobs(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["optional-bounded-external-tool-jobs"]
        self.assertEqual(feature["status"], "OPTIONAL")
        self.assertTrue(feature["adapterOwned"])
        self.assertTrue(feature["immutableAttempts"])
        self.assertFalse(feature["coreNetworkCalls"])
        self.assertFalse(feature["ordinaryWorkflowStateAllocated"])
        self.assertFalse(feature["lifecycleAuthority"])

    def test_publication_manifest_exposes_release_accounting_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}[
            "release-accounting-and-session-handoff"
        ]

        self.assertEqual(feature["status"], "ADVISORY")
        self.assertFalse(feature["missingTelemetryIsZero"])
        self.assertFalse(feature["workflowAuthority"])
        self.assertFalse(feature["rawTranscriptRequired"])

    def test_publication_manifest_exposes_workflow_economics_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}[
            "workflow-economics-and-regression-evidence"
        ]

        self.assertEqual(feature["status"], "ADVISORY")
        self.assertTrue(feature["stableWorkloadIdentityRequired"])
        self.assertTrue(feature["predeclaredPairRequiredForImplementationChange"])
        self.assertFalse(feature["missingTelemetryIsImprovement"])
        self.assertFalse(feature["weakerAssuranceIsImprovement"])
        self.assertFalse(feature["automaticApply"])
        self.assertFalse(feature["workflowAuthority"])

    def test_publication_manifest_exposes_review_efficiency_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}[
            "review-efficiency-and-evidence-independence"
        ]

        self.assertEqual(feature["status"], "ADVISORY")
        self.assertTrue(feature["qualityFloorPreserved"])
        self.assertFalse(feature["missingTelemetryIsZero"])
        self.assertFalse(feature["automaticApply"])
        self.assertFalse(feature["reviewerTextExecutable"])

    def test_publication_manifest_exposes_delta_audit_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["rework-delta-audit"]

        self.assertEqual(feature["status"], "OPTIONAL")
        self.assertFalse(feature["commandsExecutedByBuilder"])
        self.assertTrue(feature["independentAcceptanceRequired"])
        self.assertTrue(feature["freshFinalAuditRequired"])
        self.assertTrue(feature["conservativeFullAuditFallback"])

    def test_publication_manifest_exposes_phase_packet_validation_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["phase-packets-and-validation-ladder"]

        self.assertEqual(feature["status"], "OPTIONAL")
        self.assertFalse(feature["workflowAuthority"])
        self.assertFalse(feature["commandsExecutedBySelector"])
        self.assertTrue(feature["releaseFullFloorPreserved"])

    def test_publication_manifest_exposes_execution_strategy_adoption_boundaries(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        feature = {item["id"]: item for item in manifest["documentedFeatures"]}["execution-strategy-adoption"]

        self.assertEqual(feature["status"], "OPTIONAL")
        self.assertTrue(feature["attemptBindingRequired"])
        self.assertFalse(feature["modelCallsStarted"])
        self.assertFalse(feature["qualityFloorMayBeLowered"])
        self.assertFalse(feature["releaseFullMayBeReplaced"])
        self.assertFalse(feature["workflowAuthority"])

    def test_publication_manifest_records_successor_adoption_boundary(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)

        self.assertEqual(manifest["successorAdoption"]["packageId"], "release-2-7")
        self.assertEqual(manifest["successorAdoption"]["requiredPredecessor"], "release-2-6")
        self.assertFalse(manifest["successorAdoption"]["sourceTracked"])
        self.assertTrue(manifest["successorAdoption"]["acceptedMergeRevisionRequiredBeforeFreeze"])

    def test_current_tree_publication_versions_match_target(self) -> None:
        result = validate_publication_tree(root=ROOT, target_version=TARGET_VERSION, target_ref=TARGET_REF)
        self.assertEqual(result["status"], "PASS", result["blockers"])
        self.assertEqual(result["targetVersion"], TARGET_VERSION)
        self.assertFalse(result["productionPromotionClaimed"])

    def test_install_codex_refs_refuse_missing_stale_and_conflicting_examples(self) -> None:
        for path, entry_id in (
            ("docs/guides/install-and-first-run.md", "install-guide-codex-ref"),
            ("docs/ru/guides/install-and-first-run.md", "install-guide-ru-codex-ref"),
        ):
            for refs in ((), ("v2.15.0",), (TARGET_REF, "v2.15.0")):
                with self.subTest(path=path, refs=refs), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
                    guide = root / path
                    guide.write_text(
                        f"python -m pip install agent-lifecycle-kit=={TARGET_VERSION}\n"
                        + "".join(
                            f"codex plugin marketplace add avksp/agent-lifecycle-kit --ref {ref}\n" for ref in refs
                        ),
                        encoding="utf-8",
                    )
                    result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)
                    self.assertEqual("FAIL", result["status"])
                    self.assertEqual({entry_id}, {row["entryId"] for row in result["blockers"]})

    def test_stale_plugin_version_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            _write_json(root / ".codex-plugin/plugin.json", {"name": "agent-lifecycle-kit", "version": "1.29.1"})
            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn("codex-root-plugin", {item["entryId"] for item in result["blockers"]})

    def test_stale_release_impact_version_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            _write_json(root / RELEASE_IMPACT_PATH, {"version": "1.29.1"})

            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)

            self.assertEqual(result["status"], "FAIL")
            self.assertEqual(
                [(item["code"], item["entryId"]) for item in result["blockers"]],
                [("publication-version-mismatch", "plugin-release-impact-version")],
            )

    def test_stale_marketplace_ref_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            _write_json(
                root / ".agents/plugins/marketplace.json",
                {
                    "name": "agent-lifecycle-kit",
                    "plugins": [
                        {
                            "name": "agent-lifecycle-kit",
                            "source": {
                                "source": "url",
                                "url": "https://github.com/avksp/agent-lifecycle-kit.git",
                                "ref": "v1.29.1",
                            },
                        }
                    ],
                },
            )
            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn("codex-marketplace-source-ref", {item["entryId"] for item in result["blockers"]})

    def test_stale_install_guide_package_pin_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            (root / "docs/guides/install-and-first-run.md").write_text(
                "python -m pip install agent-lifecycle-kit==1.29.1\n",
                encoding="utf-8",
            )
            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn("install-guide-package-pin", {item["entryId"] for item in result["blockers"]})

    def test_secondary_stale_package_pin_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            path = root / "docs/guides/install-and-first-run.md"
            path.write_text(
                path.read_text(encoding="utf-8") + "agent-lifecycle-kit==1.29.1\n",
                encoding="utf-8",
            )

            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)

            self.assertEqual(result["status"], "FAIL")
            self.assertIn("install-guide-package-pin", {item["entryId"] for item in result["blockers"]})

    def test_stale_changelog_release_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            (root / "CHANGELOG.md").write_text("## 1.29.1 - 2026-01-01\n", encoding="utf-8")

            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)

            self.assertEqual(result["status"], "FAIL")
            self.assertIn("changelog-release-version", {item["entryId"] for item in result["blockers"]})

    def test_stale_release_economics_fixture_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            _write_json(
                root / accounting_fixture_path(TARGET_VERSION),
                {"releaseId": "2.8.0"},
            )

            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)

            self.assertEqual(result["status"], "FAIL")
            self.assertIn("release-accounting-fixture", {item["entryId"] for item in result["blockers"]})

    def test_stale_russian_docs_prose_version_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref=TARGET_REF)
            path = root / "docs/ru/README.md"
            path.write_text(
                path.read_text(encoding="utf-8").replace(
                    f"**Версия:** {TARGET_VERSION}",
                    "**Версия:** 1.29.1",
                ),
                encoding="utf-8",
            )

            result = validate_publication_tree(root=root, target_version=TARGET_VERSION, target_ref=TARGET_REF)

            self.assertEqual(result["status"], "FAIL")
            self.assertIn("docs-index-ru-prose-version", {item["entryId"] for item in result["blockers"]})

    def test_publication_manifest_tracks_every_exact_package_pin(self) -> None:
        manifest = build_publication_manifest(target_version=TARGET_VERSION, target_ref=TARGET_REF)
        pin_paths = {entry["path"] for entry in manifest["entries"] if entry["fieldForm"] == "package.pin"}
        self.assertEqual(
            pin_paths,
            {
                "README.md",
                "docs/README.md",
                "docs/ru/README.md",
                "docs/guides/install-and-first-run.md",
                "docs/ru/guides/install-and-first-run.md",
                "docs/reference/cli.md",
                "docs/ru/reference/cli.md",
            },
        )

    def test_cli_writes_fail_evidence_and_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_publication_fixture(root, version=TARGET_VERSION, ref="v1.29.1")
            evidence = root / "evidence.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(TOOLS_RELEASE / "validate_publication_versions.py"),
                    "--root",
                    str(root),
                    "--target-version",
                    TARGET_VERSION,
                    "--target-ref",
                    TARGET_REF,
                    "--evidence",
                    str(evidence),
                ],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            payload = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertEqual(payload["schemaVersion"], "agent-publication-version-validation.v1")
            self.assertEqual(payload["status"], "FAIL")


def _write_publication_fixture(root: Path, *, version: str, ref: str) -> None:
    (root / "src/agent_lifecycle").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "agent-lifecycle-kit"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "uv.lock").write_text(
        f'version = 1\n\n[[package]]\nname = "agent-lifecycle-kit"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "src/agent_lifecycle/_version.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "CHANGELOG.md").write_text(f"## {version} - 2026-01-01\n", encoding="utf-8")
    _write_json(
        root / accounting_fixture_path(version),
        {"releaseId": version},
    )
    _write_json(root / "tests/cli/fixtures/external-consumer-cases.json", {"testedVersions": [version]})
    _write_json(root / RELEASE_IMPACT_PATH, {"version": version})
    for path in (
        ".codex-plugin/plugin.json",
        ".claude-plugin/plugin.json",
        ".cursor-plugin/plugin.json",
        "adapters/claude/.claude-plugin/plugin.json",
        "adapters/codex/.codex-plugin/plugin.json",
        "adapters/cursor/.cursor-plugin/plugin.json",
    ):
        _write_json(root / path, {"name": "agent-lifecycle-kit", "version": version})
    _write_json(
        root / ".agents/plugins/marketplace.json",
        {
            "name": "agent-lifecycle-kit",
            "plugins": [
                {
                    "name": "agent-lifecycle-kit",
                    "source": {
                        "source": "url",
                        "url": "https://github.com/avksp/agent-lifecycle-kit.git",
                        "ref": ref,
                    },
                }
            ],
        },
    )
    _write_json(
        root / ".claude-plugin/marketplace.json",
        {
            "name": "agent-lifecycle-kit",
            "plugins": [
                {
                    "name": "agent-lifecycle-kit",
                    "source": {"source": "github", "repo": "avksp/agent-lifecycle-kit", "ref": ref},
                    "version": version,
                }
            ],
        },
    )
    _write_json(
        root / ".cursor-plugin/marketplace.json",
        {
            "name": "agent-lifecycle-kit",
            "metadata": {"version": version},
            "plugins": [{"name": "agent-lifecycle-kit", "source": ".", "version": version}],
        },
    )
    for path in (
        "README.md",
        "docs/README.md",
        "docs/ru/README.md",
        "docs/guides/install-and-first-run.md",
        "docs/ru/guides/install-and-first-run.md",
        "docs/reference/cli.md",
        "docs/ru/reference/cli.md",
    ):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"python -m pip install agent-lifecycle-kit=={version}\n", encoding="utf-8")
    for path in ("docs/guides/install-and-first-run.md", "docs/ru/guides/install-and-first-run.md"):
        guide = root / path
        guide.write_text(
            guide.read_text(encoding="utf-8") + f"codex plugin marketplace add avksp/agent-lifecycle-kit --ref {ref}\n",
            encoding="utf-8",
        )
    russian_index = root / "docs/ru/README.md"
    russian_index.write_text(
        russian_index.read_text(encoding="utf-8") + f"**Версия:** {version}\n",
        encoding="utf-8",
    )


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
