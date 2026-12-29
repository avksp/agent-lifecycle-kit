"""Runtime validation for the closed canonical plan manifest contract."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.authority_text import require_manifest_text
from agent_lifecycle.contracts.immutable_input_schemas import validate_a5_plan_policy, validate_a5_policy
from agent_lifecycle.contracts.operator_signature_schemas import require_operator_authority
from agent_lifecycle.contracts.ownership_paths import (
    authority_paths_overlap,
    is_under_authority_path,
    normalize_authority_path,
    require_declared_output_footprint,
    require_manifest_authority_paths,
    require_output_footprint,
)
from agent_lifecycle.contracts.plan_manifest_schemas import (
    MANIFEST_SCHEMA,
    MANIFEST_VALIDATION_SCHEMA,
)
from agent_lifecycle.contracts.prerequisites import prerequisite_dependencies
from agent_lifecycle.contracts.review_remedy_schemas import require_remedy_authority
from agent_lifecycle.contracts.reviewer_identity_schemas import require_reviewer_attestation_authority
from agent_lifecycle.research.preflight import decision_research_blockers

_TOP_LEVEL = {
    "operatorSignaturePolicy",
    "operatorSignatureAuthority",
    "reviewerAttestationPolicy",
    "reviewerAttestationAuthority",
    "schemaVersion",
    "status",
    "planRevision",
    "package",
    "planFiles",
    "packageIntegrity",
    "author",
    "baseRevision",
    "importState",
    "externalImport",
    "specification",
    "readOnly",
    "forbiddenWrites",
    "leadOwned",
    "workstreams",
    "acceptance",
    "acceptanceCriteria",
    "validation",
    "orchestration",
    "implementationAudit",
    "developerOverview",
    "releaseTarget",
    "releaseImpact",
    "nonGoals",
    "finalAuditGates",
    "securityGates",
    "sandbox",
    "runtimePolicy",
    "budgetPolicy",
    "budgets",
    "contextLimits",
    "dependsOn",
    "reviewMesh",
    "reviewRemedyAuthority",
    "contextCheckpointPolicy",
    "controllerGates",
    "planReview",
    "repositoryReferences",
    "tierResolution",
    "taskTemplates",
    "compatibility",
    "extensions",
    "immutableInput",
}

_PACKAGE = {"id", "title", "workspaceRoot", "artifactRoot", "root", "planArtifactRoot"}
_AUTHOR = {"id", "surface", "runId"}
_BASE_REVISION = {"ref", "sha"}
_PACKAGE_INTEGRITY = {
    "required",
    "lockSchemaVersion",
    "inventorySource",
    "undeclaredTopLevelFiles",
    "allowedUnlistedFiles",
}
_SPECIFICATION = {
    "tier",
    "intent",
    "status",
    "source",
    "requirements",
    "tierResolutionRequest",
    "revision",
    "artifact",
    "completionCheck",
    "goal",
    "constraints",
    "nonGoals",
    "scope",
}
_REQUIREMENT = {"id", "description", "title", "priority", "source", "acceptanceIds", "evidenceIds", "owner"}
_WORKSTREAM = {
    "id",
    "title",
    "owner",
    "reviewer",
    "dependsOn",
    "writes",
    "readOnly",
    "forbiddenWrites",
    "leadOwned",
    "launchGate",
    "capabilityHints",
    "requiredTools",
    "contextRefs",
    "acceptanceIds",
    "evidenceIds",
    "executionPolicy",
    "artifactPaths",
    "required",
    "plannedItems",
    "modelRoute",
    "reviewMesh",
    "reviewRemedyAuthority",
    "controllerGates",
    "taskShape",
    "qualityFloor",
    "immutableInput",
    "decisionResearch",
}
_ACCEPTANCE = {"criteria", "evidence", "releaseGate", "qualityFloor"}
_CRITERION = {
    "title",
    "id",
    "requirementIds",
    "evidenceIds",
    "independentEvidenceIds",
    "independence",
    "statement",
    "description",
    "source",
    "priority",
}
_EVIDENCE = {"id", "description", "source", "validation", "artifactPath", "required"}
_VALIDATION = {"commands", "extraEvidence", "checkCatalog", "validationLadderProfile"}
_VALIDATION_CHECK_CATALOG = {"schemaVersion", "checks", "catalogDigest"}
_VALIDATION_CHECK = {"id", "commandDigest"}
_VALIDATION_LADDER_REFERENCE = {"path", "digest"}
_ORCHESTRATION = {
    "startMode",
    "remediationMode",
    "maxPlanReviewRounds",
    "maxTaskAttempts",
    "maxParallelTasks",
    "maxValidationRunsPerTask",
    "maxToolCallsPerIteration",
    "maxUsageIterationsPerAttempt",
    "maxToolCallsPerTask",
    "maxToolCallsPerRun",
    "maxReportedTokensPerTask",
    "maxReportedTokensPerRun",
    "maxEvidenceArtifactBytes",
    "maxEvidenceBytesPerTask",
    "maxEvidenceBytesPerRun",
    "maxTaskWallSeconds",
    "maxRunWallSeconds",
    "maxContextBytes",
    "maxRenderedPacketBytes",
    "stateFile",
    "eventLog",
    "stepReviewRequired",
    "finalAuditRequired",
}
_IMPLEMENTATION_AUDIT = {"required", "finalRequired"}
_AUTHORITY_MARKERS = {
    "writes",
    "readOnly",
    "forbiddenWrites",
    "leadOwned",
    "dependsOn",
    "acceptanceIds",
    "evidenceIds",
    "requirementIds",
    "commands",
    "integrationSeams",
    "forbiddenWriteExceptions",
    "ordering",
    "exceptions",
    "budget",
    "budgets",
    "maxAttempts",
    "maxInvocations",
    "maxWallSeconds",
    "execution",
    "authority",
}

_JSON_TYPE_NAMES = {
    type(None): "null",
    bool: "boolean",
    dict: "object",
    list: "array",
    str: "string",
    int: "integer",
    float: "number",
}
_MAX_ARTIFACT_ROOT_DIAGNOSTICS = 16
_MAX_ARTIFACT_ROOT_DIAGNOSTIC_BYTES = 64 * 1024


def validate_plan_manifest_contract(manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate the manifest envelope without executing any plan command."""

    if not isinstance(manifest, dict):
        return _result(manifest, [_blocker("plan-manifest-object-required", "plan manifest must be an object")])
    blockers = _path_list_blockers(manifest)
    if blockers:
        return _result(manifest, blockers)
    require_manifest_text(manifest)
    require_manifest_authority_paths(manifest)
    try:
        prerequisite_dependencies(manifest)
    except LifecycleError as exc:
        blockers.append(_blocker(exc.code, exc.message))
    try:
        require_declared_output_footprint(manifest)
    except LifecycleError as exc:
        blockers.append(_blocker(exc.code, exc.message))
    if manifest.get("schemaVersion") != MANIFEST_SCHEMA:
        blockers.append(_blocker("plan-manifest-schema-unsupported", "plan manifest schemaVersion is unsupported"))
    _unknown_keys(manifest, _TOP_LEVEL, "manifest", blockers)
    if manifest.get("status") not in {"DRAFT", "REOPENED", "FROZEN"}:
        blockers.append(_blocker("plan-manifest-status-invalid", "plan manifest status is invalid"))
    revision = manifest.get("planRevision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        blockers.append(_blocker("plan-manifest-revision-invalid", "planRevision must be a positive integer"))
    package = manifest.get("package")
    if not isinstance(package, dict):
        blockers.append(_blocker("plan-manifest-package-invalid", "package must be an object"))
    else:
        _unknown_keys(package, _PACKAGE, "package", blockers)
        if not isinstance(package.get("id"), str) or not package["id"].strip():
            blockers.append(_blocker("plan-manifest-package-id-missing", "package.id is required"))
    try:
        require_remedy_authority(manifest)
    except LifecycleError as exc:
        blockers.append(_blocker(exc.code, exc.message))
    _validate_nested(manifest, blockers)
    blockers.extend(_artifact_path_blockers(manifest))
    _validate_immutable_input_policy(manifest, blockers)
    blockers.extend(decision_research_blockers(manifest))
    _validate_extensions(manifest.get("extensions"), blockers)
    return _result(manifest, blockers)


def require_plan_manifest_contract(manifest: dict[str, Any]) -> dict[str, Any]:
    """Raise a stable lifecycle error when the canonical contract fails."""

    from agent_lifecycle.contracts import LifecycleError

    result = validate_plan_manifest_contract(manifest)
    if result["status"] != "PASS":
        raise LifecycleError(
            "plan-manifest-contract-failed", "canonical plan manifest contract failed", {"validation": result}
        )
    return result


def require_plan_manifest_path_lists(manifest: dict[str, Any]) -> None:
    """Check path list types before any inventory or ownership projection."""
    blockers = _path_list_blockers(manifest)
    if blockers:
        raise LifecycleError(
            "plan-manifest-contract-failed",
            "plan manifest path list contract failed",
            {"validation": _result(manifest, blockers)},
        )


def _path_list_blockers(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    # One exact error is enough to refuse the manifest and keeps the receipt bounded.
    blocker = _first_path_list_type_blocker(manifest, ("readOnly", "forbiddenWrites", "planFiles"), "")
    workstreams = manifest.get("workstreams")
    if blocker is None and isinstance(workstreams, list):
        for index, workstream in enumerate(workstreams):
            if isinstance(workstream, dict):
                blocker = _first_path_list_type_blocker(
                    workstream, ("writes", "readOnly", "forbiddenWrites"), f"workstreams[{index}]."
                )
                if blocker is not None:
                    break
    if blocker is None:
        return []
    if manifest.get("status") == "FROZEN":
        blocker["correctiveAction"] = {
            "kind": "CREATE_NEW_PLAN_REVISION",
            "message": "Correct the path list in a new revision and follow its review and freeze requirements.",
        }
    return [blocker]


def _first_path_list_type_blocker(
    container: dict[str, Any], fields: tuple[str, ...], prefix: str
) -> dict[str, Any] | None:
    for field in fields:
        if field not in container:
            continue
        value = container[field]
        locus = prefix + field
        if not isinstance(value, list):
            return _path_list_type_blocker(field, locus, "array", value)
        for index, item in enumerate(value):
            if not isinstance(item, str):
                return _path_list_type_blocker(field, f"{locus}[{index}]", "string", item)
    return None


def _path_list_type_blocker(field: str, locus: str, expected: str, value: Any) -> dict[str, Any]:
    actual = _JSON_TYPE_NAMES.get(type(value), type(value).__name__)
    return _blocker(
        "plan-manifest-path-list-type",
        f"{locus} expected {expected}, got {actual}",
        {"field": field, "locus": locus, "expected": expected, "actual": actual},
    )


def require_plan_artifact_paths(manifest: dict[str, Any]) -> None:
    """Apply the same closed artifact roles to legacy executable envelopes."""
    blockers = _artifact_path_blockers(manifest)
    if blockers:
        raise LifecycleError("plan-artifact-paths-invalid", "plan artifact paths are invalid", {"blockers": blockers})


def plan_artifact_root_diagnostics(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Describe out-of-root evidence in manifest order within the display budget."""
    package = manifest.get("package")
    acceptance = manifest.get("acceptance")
    workstreams = manifest.get("workstreams")
    evidence = acceptance.get("evidence") if isinstance(acceptance, dict) else None
    root = _concrete_evidence_path(package.get("artifactRoot")) if isinstance(package, dict) else None
    if root is None or not isinstance(evidence, list) or not isinstance(workstreams, list):
        return []

    owners = _diagnostic_evidence_owners(workstreams)
    declarations = _required_artifact_declarations(evidence)
    declared = Counter(evidence_id for _, evidence_id, _ in declarations)
    diagnostics: list[dict[str, Any]] = []
    remaining_bytes = _MAX_ARTIFACT_ROOT_DIAGNOSTIC_BYTES - len(b"[]")
    for index, evidence_id, path in declarations:
        if declared[evidence_id] != 1 or is_under_authority_path(path, root):
            continue
        assigned = owners.get(evidence_id, [])
        if len(assigned) != 1:
            continue
        workstream_id, writes, explicit = assigned[0]
        if not isinstance(workstream_id, str) or not workstream_id.strip():
            continue
        if not any(is_under_authority_path(path, prefix) for prefix in writes):
            continue
        diagnostic = {
            "code": "plan-evidence-outside-artifact-root",
            "severity": "info" if explicit else "warning",
            "message": "Required evidence in the workstream's writes is outside package.artifactRoot.",
            "context": {
                "evidenceId": evidence_id,
                "workstreamId": workstream_id,
                "artifactRoot": root,
                "artifactPath": path,
                "sourceField": f"acceptance.evidence[{index}].artifactPath",
                "taskArtifactPaths": "explicit" if explicit else "defaulted",
            },
        }
        separator_bytes = 1 if diagnostics else 0
        diagnostic_bytes = len(canonical_bytes(diagnostic)) + separator_bytes
        if diagnostic_bytes > remaining_bytes:
            continue
        remaining_bytes -= diagnostic_bytes
        diagnostics.append(diagnostic)
        if len(diagnostics) == _MAX_ARTIFACT_ROOT_DIAGNOSTICS:
            break
    return diagnostics


def _diagnostic_evidence_owners(workstreams: list[Any]) -> dict[str, list[tuple[Any, list[str], bool]]]:
    owners: dict[str, list[tuple[Any, list[str], bool]]] = defaultdict(list)
    for workstream in workstreams:
        evidence_ids = workstream.get("evidenceIds") if isinstance(workstream, dict) else None
        if not isinstance(evidence_ids, list):
            continue
        writes = workstream.get("writes")
        prefixes = [_concrete_evidence_path(path) for path in writes] if isinstance(writes, list) else []
        owner = (workstream.get("id"), [path for path in prefixes if path is not None], "artifactPaths" in workstream)
        for evidence_id in {item for item in evidence_ids if isinstance(item, str) and item}:
            owners[evidence_id].append(owner)
    return owners


def _required_artifact_declarations(evidence: list[Any]) -> list[tuple[int, str, str]]:
    declarations = []
    for index, entry in enumerate(evidence):
        if not isinstance(entry, dict) or entry.get("required") is not True:
            continue
        evidence_id = entry.get("id")
        if not isinstance(evidence_id, str) or not evidence_id.strip():
            continue
        path = _concrete_evidence_path(entry.get("artifactPath"))
        if path is not None:
            declarations.append((index, evidence_id, path))
    return declarations


def _concrete_evidence_path(path: Any) -> str | None:
    if not isinstance(path, str) or "{" in path or "}" in path:
        return None
    try:
        return normalize_authority_path(path)
    except LifecycleError:
        # A display advisory cannot add validation to a previously accepted plan.
        return None


def _artifact_path_blockers(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    outputs: list[str] = []
    seen: set[str] = set()
    protected = [
        p
        for key in ("readOnly", "forbiddenWrites")
        for values in [manifest.get(key, [])]
        if isinstance(values, list)
        for p in values
        if isinstance(p, str)
    ]
    workstreams = manifest.get("workstreams", [])
    if not isinstance(workstreams, list):
        return blockers
    for task in workstreams:
        if not isinstance(task, dict) or "artifactPaths" not in task:
            continue
        roles = task["artifactPaths"]
        if not isinstance(roles, dict) or set(roles) != {"result", "review"}:
            blockers.append(
                _blocker("plan-artifact-roles-invalid", "artifactPaths must contain result and review only")
            )
            continue
        for raw in roles.values():
            try:
                if (
                    not isinstance(raw, str)
                    or "{" in raw.replace("{attempt}", "")
                    or "}" in raw.replace("{attempt}", "")
                ):
                    raise LifecycleError("plan-artifact-path-invalid", "artifact path or attempt template is invalid")
                path = normalize_authority_path(raw, label="artifact path")
                key = path.casefold()
                if key in seen:
                    raise LifecycleError("plan-artifact-path-duplicate", "artifact paths must be distinct")
                if any(authority_paths_overlap(key, normalize_authority_path(p).casefold()) for p in protected):
                    raise LifecycleError("plan-output-conflict", "artifact path overlaps protected authority")
                seen.add(key)
                outputs.append(path)
            except LifecycleError as exc:
                blockers.append(_blocker(exc.code, exc.message))
    try:
        require_output_footprint(manifest, outputs)
    except LifecycleError as exc:
        blockers.append(_blocker(exc.code, exc.message))
    return blockers


def _signature_policy_blockers(manifest: dict[str, Any], blockers: list[dict[str, Any]]) -> None:
    try:
        require_operator_authority(manifest)
        reviewer = require_reviewer_attestation_authority(manifest)
        if reviewer is not None and reviewer["mode"] == "required":
            _require_reviewer_assignments(manifest, reviewer)
    except LifecycleError as exc:
        blockers.append(_blocker(exc.code, exc.message))


def _require_reviewer_assignments(manifest: dict[str, Any], policy: dict[str, Any]) -> None:
    assignments = {"freeze", "final-audit"}
    implementation = manifest.get("implementationAudit")
    task_audits = isinstance(implementation, dict) and implementation.get("required") is True
    if isinstance(implementation, dict) and implementation.get("finalRequired") is True:
        assignments.add("final-implementation-audit")
    streams = manifest.get("workstreams")
    for workstream in streams if isinstance(streams, list) else []:
        if not isinstance(workstream, dict) or not isinstance(workstream.get("id"), str):
            continue
        task_id = workstream["id"]
        assignments.add(f"task-review:{task_id}")
        if task_audits:
            assignments.add(f"implementation-audit:{task_id}")
    missing = sorted(assignments - policy["assignments"].keys())
    if missing:
        raise LifecycleError(
            "reviewer-assignment-required",
            "Required reviewer policy has missing phase or task assignments",
            {"assignments": missing},
        )


def _specification_requirement_shapes(specification: Any, blockers: list[dict[str, Any]]) -> None:
    if not isinstance(specification, dict):
        return
    requirements = specification.get("requirements")
    if not isinstance(requirements, list):
        return
    for index, requirement in enumerate(requirements):
        _object_keys(requirement, _REQUIREMENT, f"specification.requirements[{index}]", blockers)


def _validate_nested(manifest: dict[str, Any], blockers: list[dict[str, Any]]) -> None:
    _signature_policy_blockers(manifest, blockers)
    _object_keys(manifest.get("author"), _AUTHOR, "author", blockers)
    _object_keys(manifest.get("baseRevision"), _BASE_REVISION, "baseRevision", blockers)
    _object_keys(manifest.get("specification"), _SPECIFICATION, "specification", blockers)
    _specification_requirement_shapes(manifest.get("specification"), blockers)
    _validate_acceptance_fields(manifest, blockers)
    _object_keys(manifest.get("validation"), _VALIDATION, "validation", blockers)
    _validate_validation_ladder_contract(manifest.get("validation"), blockers)
    orchestration = manifest.get("orchestration", {})
    _object_keys(orchestration, _ORCHESTRATION, "orchestration", blockers)
    _validate_remediation_policy(orchestration, blockers)
    implementation_audit = manifest.get("implementationAudit")
    _object_keys(implementation_audit, _IMPLEMENTATION_AUDIT, "implementationAudit", blockers)
    _validate_implementation_audit_policy(implementation_audit, blockers)
    integrity = manifest.get("packageIntegrity")
    if integrity is not None:
        if not isinstance(integrity, dict):
            blockers.append(_blocker("plan-manifest-package-integrity-invalid", "packageIntegrity must be an object"))
        else:
            _unknown_keys(integrity, _PACKAGE_INTEGRITY, "packageIntegrity", blockers)
            if integrity.get("lockSchemaVersion") not in {"agent-plan-lock.v1", "agent-plan-lock.v2"}:
                blockers.append(
                    _blocker("plan-manifest-lock-schema-invalid", "packageIntegrity lock schema is unsupported")
                )
            if integrity.get("inventorySource") not in {None, "planFiles"}:
                blockers.append(
                    _blocker("plan-manifest-inventory-source-invalid", "package integrity inventory must use planFiles")
                )
            if integrity.get("undeclaredTopLevelFiles") not in {None, "reject"}:
                blockers.append(
                    _blocker("plan-manifest-undeclared-policy-invalid", "undeclared top-level files must be rejected")
                )
            allowed_files = integrity.get("allowedUnlistedFiles")
            if allowed_files is not None and (
                not isinstance(allowed_files, list)
                or any(not isinstance(item, str) or not item for item in allowed_files)
            ):
                blockers.append(
                    _blocker(
                        "plan-manifest-allowed-files-invalid", "allowedUnlistedFiles must be a non-empty string list"
                    )
                )
    workstreams = manifest.get("workstreams")
    if isinstance(workstreams, list):
        for index, workstream in enumerate(workstreams):
            _object_keys(workstream, _WORKSTREAM, f"workstreams[{index}]", blockers)


def _validate_acceptance_fields(manifest: dict[str, Any], blockers: list[dict[str, Any]]) -> None:
    _object_keys(manifest.get("acceptance"), _ACCEPTANCE, "acceptance", blockers)
    acceptance = manifest.get("acceptance")
    if isinstance(acceptance, dict):
        for key, allowed_keys in (("criteria", _CRITERION), ("evidence", _EVIDENCE)):
            values = acceptance.get(key)
            if isinstance(values, list):
                for index, value in enumerate(values):
                    _object_keys(value, allowed_keys, f"acceptance.{key}[{index}]", blockers)
    criteria = manifest.get("acceptanceCriteria")
    if isinstance(criteria, list):
        for index, criterion in enumerate(criteria):
            _object_keys(criterion, _CRITERION, f"acceptanceCriteria[{index}]", blockers)


def _validate_immutable_input_policy(manifest: dict[str, Any], blockers: list[dict[str, Any]]) -> None:
    """Bind every applicable task policy to an explicit, closed plan marker."""
    marked = "immutableInput" in manifest
    plan_policy = None
    if marked:
        try:
            plan_policy = validate_a5_plan_policy(manifest["immutableInput"])
        except LifecycleError as exc:
            blockers.append(_blocker("plan-a5-policy-invalid", exc.message))
    workstreams = manifest.get("workstreams")
    if not isinstance(workstreams, list):
        return
    for index, task in enumerate(workstreams):
        if not isinstance(task, dict):
            continue
        if not marked:
            if "immutableInput" in task:
                blockers.append(
                    _blocker(
                        "plan-a5-policy-without-marker", f"workstreams[{index}] has A5 policy without a plan marker"
                    )
                )
            continue
        if "immutableInput" not in task:
            blockers.append(_blocker("plan-a5-task-policy-missing", f"workstreams[{index}] lacks A5 policy"))
            continue
        try:
            policy = validate_a5_policy(task["immutableInput"])
        except LifecycleError as exc:
            blockers.append(_blocker("plan-a5-task-policy-invalid", f"workstreams[{index}]: {exc.message}"))
            continue
        if (
            plan_policy is not None
            and plan_policy["defaultRequirement"] == "STRONG_A5"
            and policy["frozenTaskRequirement"] != "STRONG_A5"
        ):
            blockers.append(
                _blocker("plan-a5-requirement-downgrade", f"workstreams[{index}] lowers the frozen A5 requirement")
            )


def _validate_remediation_policy(value: Any, blockers: list[dict[str, Any]]) -> None:
    if not isinstance(value, dict):
        if value is None:
            blockers.append(_blocker("plan-orchestration-invalid", "orchestration must be an object"))
        return
    review_rounds = value.get("maxPlanReviewRounds", 1)
    if not isinstance(review_rounds, int) or isinstance(review_rounds, bool) or not 1 <= review_rounds <= 10:
        blockers.append(
            _blocker(
                "plan-review-round-budget-invalid",
                "orchestration.maxPlanReviewRounds must be an integer from 1 through 10",
            )
        )
    _validate_task_remediation(value, blockers)


def remediation_policy_summary(manifest: dict[str, Any]) -> dict[str, Any]:
    """Describe plan intent only, including on blocked workflow receipts."""
    policy = manifest.get("orchestration", {})
    blockers: list[dict[str, Any]] = []
    if isinstance(policy, dict):
        _validate_task_remediation(policy, blockers)
    else:
        blockers.append(_blocker("plan-orchestration-invalid", "orchestration must be an object"))
    if blockers:
        return {"status": "INVALID", "blockers": blockers, "authorityClaimed": False}
    mode = policy.get("remediationMode", "off")
    result = {
        "remediationMode": mode,
        "maxTaskAttempts": policy.get("maxTaskAttempts", 1),
        "remediationModeSource": "manifest" if "remediationMode" in policy else "default",
        "maxTaskAttemptsSource": "manifest" if "maxTaskAttempts" in policy else "default",
        "onRework": "plan-amendment" if mode == "off" else "task-review-apply",
        "onExhaustion": "plan-amendment",
        "authorityClaimed": False,
    }
    if "remediationMode" not in policy:
        result["hint"] = "For bounded-auto, explicitly set remediationMode and maxTaskAttempts (2-10) before freeze."
    return result


def _validate_task_remediation(value: dict[str, Any], blockers: list[dict[str, Any]]) -> None:
    mode = value.get("remediationMode", "off")
    attempts = value.get("maxTaskAttempts", 1)
    if mode not in ("off", "ask", "bounded-auto"):
        blockers.append(
            _blocker(
                "plan-remediation-mode-invalid",
                "orchestration.remediationMode must be off, ask or bounded-auto",
            )
        )
        return
    if not isinstance(attempts, int) or isinstance(attempts, bool) or not 1 <= attempts <= 10:
        blockers.append(
            _blocker(
                "plan-task-attempt-budget-invalid",
                "orchestration.maxTaskAttempts must be an integer from 1 through 10",
            )
        )
        return
    if mode in {"ask", "bounded-auto"} and attempts < 2:
        blockers.append(
            _blocker(
                "plan-remediation-attempt-budget-too-low",
                "enabled remediation requires maxTaskAttempts of at least 2",
            )
        )


def _validate_implementation_audit_policy(value: Any, blockers: list[dict[str, Any]]) -> None:
    if value is None or not isinstance(value, dict):
        return
    required = value.get("required")
    final_required = value.get("finalRequired")
    if not isinstance(required, bool):
        blockers.append(
            _blocker(
                "plan-implementation-audit-required-invalid",
                "implementationAudit.required must be a boolean",
            )
        )
    if not isinstance(final_required, bool):
        blockers.append(
            _blocker(
                "plan-implementation-audit-final-required-invalid",
                "implementationAudit.finalRequired must be a boolean",
            )
        )
    if final_required is True and required is not True:
        blockers.append(
            _blocker(
                "plan-implementation-audit-final-without-task",
                "a required final implementation audit also requires per-task implementation audits",
            )
        )


def _object_keys(value: Any, allowed: set[str], path: str, blockers: list[dict[str, Any]]) -> None:
    if value is None:
        return
    if path == "author" and isinstance(value, str):
        return
    if not isinstance(value, dict):
        blockers.append(_blocker("plan-manifest-nested-object-invalid", f"{path} must be an object", {"path": path}))
        return
    _unknown_keys(value, allowed, path, blockers)


def _validate_validation_ladder_contract(value: Any, blockers: list[dict[str, Any]]) -> None:
    if not isinstance(value, dict):
        return
    catalog = value.get("checkCatalog")
    reference = value.get("validationLadderProfile")
    if catalog is not None:
        _object_keys(catalog, _VALIDATION_CHECK_CATALOG, "validation.checkCatalog", blockers)
        if isinstance(catalog, dict):
            if catalog.get("schemaVersion") != "agent-validation-check-catalog.v1":
                blockers.append(
                    _blocker("plan-validation-catalog-schema-invalid", "validation catalog schema is invalid")
                )
            if not _is_digest(catalog.get("catalogDigest")):
                blockers.append(
                    _blocker("plan-validation-catalog-digest-invalid", "validation catalog digest is invalid")
                )
            checks = catalog.get("checks")
            if not isinstance(checks, list) or not checks:
                blockers.append(
                    _blocker("plan-validation-catalog-checks-invalid", "validation catalog checks are required")
                )
            else:
                for index, check in enumerate(checks):
                    _object_keys(check, _VALIDATION_CHECK, f"validation.checkCatalog.checks[{index}]", blockers)
                    if not isinstance(check, dict) or not isinstance(check.get("id"), str) or not check["id"]:
                        blockers.append(_blocker("plan-validation-check-id-invalid", "validation check id is required"))
                    elif not _is_digest(check.get("commandDigest")):
                        blockers.append(
                            _blocker(
                                "plan-validation-check-digest-invalid", "validation check commandDigest is invalid"
                            )
                        )
    if reference is not None:
        _object_keys(reference, _VALIDATION_LADDER_REFERENCE, "validation.validationLadderProfile", blockers)
        if isinstance(reference, dict):
            if not isinstance(reference.get("path"), str) or not reference["path"]:
                blockers.append(_blocker("plan-validation-profile-path-invalid", "validation profile path is required"))
            if not _is_digest(reference.get("digest")):
                blockers.append(
                    _blocker("plan-validation-profile-digest-invalid", "validation profile digest is invalid")
                )


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _unknown_keys(value: dict[str, Any], allowed: set[str], path: str, blockers: list[dict[str, Any]]) -> None:
    for key in sorted(set(value).difference(allowed)):
        code = "plan-manifest-authority-field-unknown" if key in _AUTHORITY_MARKERS else "plan-manifest-field-unknown"
        blockers.append(_blocker(code, f"unknown field at {path}: {key}", {"path": path, "field": key}))


def _validate_extensions(value: Any, blockers: list[dict[str, Any]]) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        blockers.append(_blocker("plan-manifest-extensions-invalid", "extensions must be an object"))
        return
    for namespace, payload in value.items():
        if not isinstance(namespace, str) or not namespace.strip() or namespace in _AUTHORITY_MARKERS:
            blockers.append(
                _blocker("plan-manifest-extension-namespace-invalid", "extensions keys must be advisory namespaces")
            )
            continue
        if namespace == "securityAnalysis":
            _validate_security_analysis_extension(payload, blockers)
        _reject_extension_authority(payload, f"extensions.{namespace}", blockers)


def _validate_security_analysis_extension(value: Any, blockers: list[dict[str, Any]]) -> None:
    """Validate the optional security policy without making it globally mandatory."""

    path = "extensions.securityAnalysis"
    if not isinstance(value, dict):
        blockers.append(_blocker("security-analysis-extension-invalid", f"{path} must be an object"))
        return
    if value.get("profileId") != "security-analysis.v1":
        blockers.append(
            _blocker("security-analysis-extension-profile-invalid", "security analysis profileId is invalid")
        )
    if value.get("activation") not in {"read-only-by-default", "explicit-plan-opt-in"}:
        blockers.append(
            _blocker("security-analysis-extension-activation-invalid", "security analysis activation is invalid")
        )
    audit = value.get("implementationAudit")
    if not isinstance(audit, dict):
        blockers.append(_blocker("security-analysis-extension-audit-invalid", "implementationAudit is required"))
    else:
        if audit.get("required") is not True:
            blockers.append(
                _blocker("security-analysis-extension-audit-required", "implementationAudit.required must be true")
            )
        if str(audit.get("minimumSeverity", "")).upper() not in {"BLOCKER", "CRITICAL", "HIGH"}:
            blockers.append(
                _blocker(
                    "security-analysis-extension-audit-threshold-invalid", "minimumSeverity must be high or stricter"
                )
            )
        if audit.get("independentVerificationRequired") is not True:
            blockers.append(
                _blocker(
                    "security-analysis-extension-independent-verification-required",
                    "independent verification is required",
                )
            )
        if audit.get("enforcedAt") != "task-acceptance":
            blockers.append(
                _blocker(
                    "security-analysis-extension-boundary-invalid", "security audit must be enforced at task acceptance"
                )
            )
        if audit.get("propagation") != "manifest-to-adopted-task":
            blockers.append(
                _blocker(
                    "security-analysis-extension-propagation-invalid", "security policy must propagate to adopted tasks"
                )
            )
    evidence = value.get("verificationEvidence")
    if evidence is not None and not isinstance(evidence, dict):
        blockers.append(
            _blocker("security-analysis-extension-evidence-invalid", "verificationEvidence must be an object")
        )


def _reject_extension_authority(value: Any, path: str, blockers: list[dict[str, Any]]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in _AUTHORITY_MARKERS:
                blockers.append(
                    _blocker("plan-manifest-extension-authority", f"extensions cannot add authority: {path}.{key}")
                )
            _reject_extension_authority(child, f"{path}.{key}", blockers)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_extension_authority(child, f"{path}[{index}]", blockers)


def _blocker(code: str, message: str, context: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"code": code, "message": message, "context": context or {}}


def _result(manifest: Any, blockers: list[dict[str, Any]]) -> dict[str, Any]:
    package_value = manifest.get("package") if isinstance(manifest, dict) else None
    package = package_value if isinstance(package_value, dict) else {}
    body = {
        "schemaVersion": MANIFEST_VALIDATION_SCHEMA,
        "status": "PASS" if not blockers else "FAIL",
        "packageId": package.get("id"),
        "planRevision": manifest.get("planRevision") if isinstance(manifest, dict) else None,
        "blockers": blockers,
    }
    return {**body, "validationDigest": canonical_digest(body)}


__all__ = ["require_plan_manifest_contract", "require_plan_manifest_path_lists", "validate_plan_manifest_contract"]
