"""Deterministic, read-only comparison of plan revisions."""

from __future__ import annotations

from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES
from agent_lifecycle.contracts.compact_plan_schemas import ORCHESTRATION_FIELDS
from agent_lifecycle.contracts.domain_language import build_domain_language_delta
from agent_lifecycle.contracts.plan_delta_schemas import (
    PLAN_DELTA_SCHEMA,
    PLAN_DELTA_VALIDATION_SCHEMA,
)
from agent_lifecycle.contracts.plan_manifest_schemas import MANIFEST_SCHEMA
from agent_lifecycle.review.validation import derive_delta_selection

_AUTHORITY_CATEGORIES = ("requirements", "writes", "acceptance", "evidence", "budgets", "risks", "gates", "terms")
_CATEGORIES = (*_AUTHORITY_CATEGORIES, "workstreams", "documentation")
_OBLIGATION_FIELDS = {"acceptance": "acceptanceIds", "evidence": "evidenceIds"}
_EVIDENCE_DECLARATION_FIELDS = ("artifactPath", "required", "validation", "source")
_BUDGET_DOCUMENTATION_FIELDS = {"description", "notes", "title"}
_CHECKPOINT_POLICY_FIELDS = {
    "enabled",
    "required",
    "milestoneEvents",
    "events",
    "maxCheckpointsPerRun",
    "retentionPolicy",
    "checkpointRoot",
    "targetContinuationTokens",
}
# Legacy S2 completeness accepts these additional budget and context declarations.
_LEGACY_BUDGET_SECTIONS = ("budgetTargets", "resourceBudgets", "contextBudget", "smallContext")
_LEGACY_VALIDATION_BUDGET_SECTIONS = ("budgetPolicy", "budgetTargets", "contextLimits")
_BUDGET_SECTIONS = ("budgets", "contextLimits")
_LEGACY_BUDGET_IDS = (
    "budgetPolicy",
    *_BUDGET_SECTIONS,
    *_LEGACY_BUDGET_SECTIONS,
    *(f"validation.{field}" for field in _LEGACY_VALIDATION_BUDGET_SECTIONS),
)
_BUDGET_ID_PREFIXES = tuple(
    f"{section}." for section in (*_LEGACY_BUDGET_IDS, "orchestration", "contextCheckpointPolicy")
)


def select_plan_review_impact(
    before_subject: dict[str, Any],
    after_subject: dict[str, Any],
) -> dict[str, Any]:
    """Expose the shared conservative selector without creating authority."""
    return derive_delta_selection(before_subject, after_subject)


def build_plan_delta(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    before_snapshot: dict[str, Any] | None = None,
    after_snapshot: dict[str, Any] | None = None,
    before_lock: dict[str, Any] | None = None,
    after_lock: dict[str, Any] | None = None,
    principles: dict[str, Any] | None = None,
    language_before: dict[str, Any] | None = None,
    language_after: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare two plans without writing or applying either artifact."""

    blockers: list[dict[str, Any]] = []
    if not isinstance(before, dict) or not isinstance(after, dict):
        blockers.append({"code": "plan-delta-input-invalid"})
        before = before if isinstance(before, dict) else {}
        after = after if isinstance(after, dict) else {}

    after_id, before_revision, after_revision = _check_plan_pair(before, after, blockers)

    before_digest = canonical_digest(before)
    after_digest = canonical_digest(after)
    _check_snapshot(before_snapshot, before_digest, "before", blockers)
    _check_snapshot(after_snapshot, after_digest, "after", blockers)
    _check_lock(before_lock, before_digest, "before", blockers)
    _check_lock(after_lock, after_digest, "after", blockers)
    if principles is not None and not isinstance(principles, dict):
        blockers.append({"code": "plan-delta-principles-invalid"})
    term_changes = _compare_domain_languages(language_before, language_after, blockers)

    projections = _projections(before, after, blockers, language_before=language_before, language_after=language_after)
    changes = {
        category: _compare(
            before_value, after_value, canonical_values=category in {"budgets", "acceptance", "evidence"}
        )
        for category, (before_value, after_value) in projections.items()
    }
    changed_categories = [category for category in _CATEGORIES if _has_changes(changes[category])]
    authority_categories = [category for category in _AUTHORITY_CATEGORIES if _has_changes(changes[category])]
    authority_impact = {
        "changed": bool(authority_categories),
        "categories": authority_categories,
        "requiresReview": bool(authority_categories),
        "requiresNewLock": bool(authority_categories),
    }
    lineage: dict[str, Any] = {
        "packageId": after_id,
        "revisionIncreased": isinstance(before_revision, int)
        and isinstance(after_revision, int)
        and after_revision > before_revision,
        "beforeSnapshotDigest": before_snapshot.get("snapshotDigest") if isinstance(before_snapshot, dict) else None,
        "afterSnapshotDigest": after_snapshot.get("snapshotDigest") if isinstance(after_snapshot, dict) else None,
        "beforeLockDigest": canonical_digest(before_lock) if isinstance(before_lock, dict) else None,
        "afterLockDigest": canonical_digest(after_lock) if isinstance(after_lock, dict) else None,
        "principlesDigest": principles.get("principlesDigest") if isinstance(principles, dict) else None,
        "domainLanguageBeforeDigest": term_changes.get("beforeDigest") if isinstance(term_changes, dict) else None,
        "domainLanguageAfterDigest": term_changes.get("afterDigest") if isinstance(term_changes, dict) else None,
    }
    body = {
        "schemaVersion": PLAN_DELTA_SCHEMA,
        "status": "PASS" if not blockers else "BLOCKED",
        "before": _identity(before, before_digest),
        "after": _identity(after, after_digest),
        "lineage": lineage,
        "changes": changes,
        "authorityImpact": authority_impact,
        "reviewRequired": bool(authority_categories),
        "newLockRequired": bool(authority_categories),
        "readOnly": True,
        "blockers": blockers,
        "modelCallsStarted": False,
        "hostLaunchStarted": False,
        "productionPromotionClaimed": False,
    }
    if term_changes is not None:
        body["termChanges"] = term_changes
    # Keep the report useful without exposing plan prose: categories and
    # digests are sufficient for a reviewer to locate the changed authority.
    lineage["changedCategories"] = changed_categories
    return _bound_plan_delta_report(body)


def _bound_plan_delta_report(body: dict[str, Any]) -> dict[str, Any]:
    report = {**body, "deltaDigest": canonical_digest(body)}
    if len(canonical_bytes(report)) + 1 <= MAX_JSON_INPUT_BYTES:
        return report

    # Keep both lock observations and every budget row even at the boundary.
    lineage = body["lineage"]
    for key in (
        "beforeSnapshotDigest",
        "afterSnapshotDigest",
        "principlesDigest",
        "domainLanguageBeforeDigest",
        "domainLanguageAfterDigest",
    ):
        if lineage.get(key) is None:
            lineage.pop(key, None)
    report = {**body, "deltaDigest": canonical_digest(body)}
    if len(canonical_bytes(report)) + 1 <= MAX_JSON_INPUT_BYTES:
        return report

    obligations = [category for category in _OBLIGATION_FIELDS if category in body["authorityImpact"]["categories"]]
    blockers = body["blockers"]
    if obligations or any(
        blocker["code"].startswith(("plan-delta-acceptance-", "plan-delta-evidence-", "plan-delta-typed-evidence-"))
        for blocker in blockers
    ):
        report = _compact_plan_delta_obligations(body, obligations)
        if len(canonical_bytes(report)) + 1 <= MAX_JSON_INPUT_BYTES:
            return report

    raise LifecycleError(
        "plan-delta-report-too-large",
        "Required plan delta observations exceed the report size limit",
        {"maxBytes": MAX_JSON_INPUT_BYTES},
    )


def _compact_plan_delta_obligations(body: dict[str, Any], obligations: list[str]) -> dict[str, Any]:
    # Keep delta-check able to read a refusal when per-ID obligation changes
    # would exceed its input limit. Preserve every budget entry. Keep other
    # details whenever they fit, starting with the companion workstream rows.
    changes = body["changes"]
    omitted: dict[str, dict[str, int]] = {}
    body["blockers"].append({"code": "plan-delta-obligation-changes-too-large", "omitted": omitted})
    body["status"] = "BLOCKED"
    remaining = [category for category in _CATEGORIES if category not in {*obligations, "workstreams", "budgets"}]
    for categories in (obligations, ["workstreams"], remaining):
        for category in categories:
            change = changes[category]
            if _has_changes(change):
                omitted[category] = {
                    "addedCount": len(change["added"]),
                    "removedCount": len(change["removed"]),
                    "changedCount": change["changedCount"],
                }
                changes[category] = _compare({}, {})
        report = {**body, "deltaDigest": canonical_digest(body)}
        if len(canonical_bytes(report)) + 1 <= MAX_JSON_INPUT_BYTES:
            break
    return report


def _check_plan_pair(
    before: dict[str, Any],
    after: dict[str, Any],
    blockers: list[dict[str, Any]],
) -> tuple[str | None, Any, Any]:
    before_id = _package_id(before)
    after_id = _package_id(after)
    if before_id is None or after_id is None:
        blockers.append({"code": "plan-delta-package-id-required"})
    elif before_id != after_id:
        blockers.append({"code": "plan-delta-package-mismatch", "before": before_id, "after": after_id})

    before_revision = before.get("planRevision")
    after_revision = after.get("planRevision")
    if (
        not isinstance(before_revision, int)
        or isinstance(before_revision, bool)
        or not isinstance(after_revision, int)
        or isinstance(after_revision, bool)
        or after_revision <= before_revision
    ):
        blockers.append({"code": "plan-delta-revision-not-increasing"})
    return after_id, before_revision, after_revision


def _compare_domain_languages(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    blockers: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if (before is None) != (after is None):
        blockers.append({"code": "plan-delta-language-pair-required"})
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    changes = build_domain_language_delta(before, after)
    if changes.get("status") != "PASS":
        blockers.append({"code": "plan-delta-language-invalid", "details": changes.get("blockers", [])})
    return changes


def validate_plan_delta(delta: dict[str, Any]) -> dict[str, Any]:
    """Validate a delta report and its self-digest."""

    blockers: list[dict[str, Any]] = []
    if not isinstance(delta, dict):
        blockers.append({"code": "plan-delta-report-invalid"})
        delta = {}
    if delta.get("schemaVersion") != PLAN_DELTA_SCHEMA:
        blockers.append({"code": "plan-delta-schema-invalid"})
    if delta.get("readOnly") is not True:
        blockers.append({"code": "plan-delta-not-read-only"})
    if delta.get("modelCallsStarted") is not False or delta.get("hostLaunchStarted") is not False:
        blockers.append({"code": "plan-delta-execution-boundary"})
    if delta.get("productionPromotionClaimed") is not False:
        blockers.append({"code": "plan-delta-production-claim"})
    expected = canonical_digest({key: value for key, value in delta.items() if key != "deltaDigest"})
    if delta.get("deltaDigest") != expected:
        blockers.append({"code": "plan-delta-digest-mismatch", "expected": expected})
    if delta.get("status") == "PASS" and delta.get("blockers"):
        blockers.append({"code": "plan-delta-status-blocker-mismatch"})
    if delta.get("status") not in {"PASS", "BLOCKED"}:
        blockers.append({"code": "plan-delta-status-invalid"})
    term_changes = delta.get("termChanges")
    if term_changes is not None:
        if not isinstance(term_changes, dict) or term_changes.get("readOnly") is not True:
            blockers.append({"code": "plan-delta-language-boundary"})
        if isinstance(term_changes, dict):
            if term_changes.get("status") != "PASS":
                blockers.append({"code": "plan-delta-language-status-invalid"})
            if term_changes.get("productionPromotionClaimed") is not False:
                blockers.append({"code": "plan-delta-language-production-claim"})
            expected_term_digest = canonical_digest(
                {key: value for key, value in term_changes.items() if key != "deltaDigest"}
            )
            if term_changes.get("deltaDigest") != expected_term_digest:
                blockers.append({"code": "plan-delta-language-digest-mismatch"})
    report = {
        "schemaVersion": PLAN_DELTA_VALIDATION_SCHEMA,
        "status": "PASS" if not blockers else "FAIL",
        "deltaStatus": delta.get("status"),
        "reviewRequired": delta.get("reviewRequired") is True,
        "newLockRequired": delta.get("newLockRequired") is True,
        "blockers": blockers,
        "deltaDigest": delta.get("deltaDigest"),
        "productionPromotionClaimed": False,
    }
    return {**report, "validationDigest": canonical_digest(report)}


def require_plan_delta_pass(validation: dict[str, Any]) -> dict[str, Any]:
    if validation.get("status") != "PASS":
        raise LifecycleError("plan-delta-validation-failed", "plan delta failed validation", {"validation": validation})
    return validation


def finding_check_plan_lineage(delta: dict[str, Any]) -> dict[str, Any]:
    """Project an accepted plan delta into the lineage a check may bind to."""

    validation = validate_plan_delta(delta)
    if validation.get("status") != "PASS" or delta.get("status") != "PASS":
        raise LifecycleError(
            "finding-check-plan-delta-invalid", "a passing plan delta is required for finding adoption"
        )
    after = _object(delta.get("after"))
    base = _object(after.get("baseRevision"))
    package_id = after.get("packageId")
    plan_revision = after.get("planRevision")
    plan_digest = after.get("planDigest")
    source_revision = base.get("sha")
    if (
        not isinstance(package_id, str)
        or not isinstance(plan_revision, int)
        or isinstance(plan_revision, bool)
        or not isinstance(plan_digest, str)
        or not isinstance(source_revision, str)
        or not package_id
        or not source_revision
    ):
        raise LifecycleError("finding-check-plan-lineage-invalid", "plan delta does not contain complete after-lineage")
    return {
        "packageId": package_id,
        "planRevision": plan_revision,
        "planDigest": plan_digest,
        "sourceRevision": source_revision,
    }


def _projections(
    before: dict[str, Any],
    after: dict[str, Any],
    blockers: list[dict[str, Any]],
    *,
    language_before: dict[str, Any] | None = None,
    language_after: dict[str, Any] | None = None,
) -> dict[str, tuple[Any, Any]]:
    before_acceptance, before_evidence = _obligations(before, "before", blockers)
    after_acceptance, after_evidence = _obligations(after, "after", blockers)
    return {
        "requirements": (
            _indexed(_object(before.get("specification")).get("requirements"), "id"),
            _indexed(_object(after.get("specification")).get("requirements"), "id"),
        ),
        "writes": (_writes(before), _writes(after)),
        "acceptance": (before_acceptance, after_acceptance),
        "evidence": (before_evidence, after_evidence),
        "budgets": (_budgets(before), _budgets(after)),
        "risks": (_risk_projection(before), _risk_projection(after)),
        "gates": (_gate_projection(before), _gate_projection(after)),
        "workstreams": (_indexed(before.get("workstreams"), "id"), _indexed(after.get("workstreams"), "id")),
        "documentation": (_documentation_projection(before), _documentation_projection(after)),
        "terms": (_language_projection(language_before), _language_projection(language_after)),
    }


def _compare(before: Any, after: Any, *, canonical_values: bool = False) -> dict[str, Any]:
    before_map = before if isinstance(before, dict) else {}
    after_map = after if isinstance(after, dict) else {}
    added = sorted(set(after_map) - set(before_map))
    removed = sorted(set(before_map) - set(after_map))
    changed = []
    for key in sorted(set(before_map) & set(after_map)):
        if not canonical_values and before_map[key] == after_map[key]:
            continue
        before_digest = canonical_digest(before_map[key])
        after_digest = canonical_digest(after_map[key])
        if not canonical_values or before_digest != after_digest:
            changed.append({"id": key, "beforeDigest": before_digest, "afterDigest": after_digest})
    return {"added": added, "removed": removed, "changed": changed, "changedCount": len(changed)}


def _indexed(items: Any, key: str) -> dict[str, Any]:
    if not isinstance(items, list):
        return {}
    result = {}
    for item in items:
        if isinstance(item, dict) and isinstance(item.get(key), str):
            result[item[key]] = item
    return result


def _writes(manifest: dict[str, Any]) -> dict[str, Any]:
    """Keep every declared use of a path, even when its spelling stays the same."""
    paths: dict[str, dict[str, Any]] = {}
    root = _object(manifest.get("package")).get("artifactRoot")
    if isinstance(root, str):
        paths[root] = {"artifactRoot": True}
    for item in _list(manifest.get("workstreams")):
        task = _object(item)
        for path in _list(task.get("writes")):
            if isinstance(path, str):
                paths.setdefault(path, {})["path"] = path
        task_id = task.get("id")
        if not isinstance(task_id, str):
            continue
        templates = _object(task.get("artifactPaths"))
        for role in ("result", "review"):
            template = templates.get(role)
            if isinstance(template, str):
                paths.setdefault(template, {}).setdefault("outputs", []).append([task_id, role])
    for declaration in paths.values():
        if "outputs" in declaration:
            declaration["outputs"].sort()
    return paths


def _obligations(
    manifest: dict[str, Any], side: str, blockers: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    acceptance = manifest.get("acceptance")
    entries = _list(_object(acceptance).get("evidence"))
    typed = any(isinstance(_object(entry).get("validation"), dict) for entry in entries)
    invalid: set[str] = set()
    routes = _obligation_routes(manifest, typed, invalid)
    criteria = routes["acceptance"]
    _project_criteria(manifest, criteria, invalid)

    evidence = routes["evidence"]
    declared: set[str] = set()
    for entry in entries:
        item = _object(entry)
        fields = {key: item[key] for key in _EVIDENCE_DECLARATION_FIELDS if key in item}
        if not fields and not typed:
            continue
        identifier = item.get("id")
        if not isinstance(identifier, str) or (typed and identifier in declared):
            invalid.add("typed-evidence-id" if typed else "evidence-id")
            continue
        if isinstance(fields.get("validation"), dict) and not _typed_evidence_id(identifier):
            invalid.add("typed-evidence-id")
            continue
        declared.add(identifier)
        if fields:
            evidence.setdefault(identifier, {}).setdefault("declarations", []).append(fields)
    # Completeness consumes extraEvidence as a set of nonempty string IDs.
    for identifier in _list(_object(manifest.get("validation")).get("extraEvidence")):
        if isinstance(identifier, str) and identifier:
            evidence.setdefault(identifier, {})["extraEvidence"] = True
    blockers.extend({"code": f"plan-delta-{reason}-invalid", "side": side} for reason in sorted(invalid))
    return criteria, evidence


def _project_criteria(manifest: dict[str, Any], criteria: dict[str, Any], invalid: set[str]) -> None:
    acceptance = manifest.get("acceptance")
    legacy = manifest.get("acceptanceCriteria")
    validated = acceptance.get("criteria") if isinstance(acceptance, dict) else legacy
    # The task packet compiler gives a supplied legacy list precedence over
    # nested criteria. Completeness and traceability prefer the nested list.
    compiled = validated if isinstance(acceptance, dict) else acceptance
    if legacy is not None:
        compiled = legacy

    owners = {key: value["workstreams"] for key, value in criteria.items() if "workstreams" in value}
    for criterion in _list(validated):
        if not isinstance(criterion, dict):
            continue
        identifier = criterion.get("id")
        if not isinstance(identifier, str):
            invalid.add("acceptance-id")
            continue
        criteria.setdefault(identifier, {}).setdefault("criteria", []).append(criterion)

    # Handoff and implementation packets resolve assignments against nested
    # criteria, falling back to an ID-only record. A legacy task-packet
    # override does not participate in this lookup.
    if isinstance(acceptance, dict):
        for identifier in owners:
            entries = criteria[identifier].get("criteria")
            if entries and len(entries[-1]) > 1:
                criteria[identifier]["phaseCriterion"] = entries[-1]

    # A traceable criterion has one owner. Track packet order within that
    # owner's selection. A shared ID uses the ordered compiler inventory so
    # projection cost stays linear even for repeated criteria and owners.
    shared = any(len(value) > 1 for value in owners.values())
    has_tasks = bool(_list(manifest.get("workstreams")))
    positions: dict[str, int] = {}
    for criterion in _list(compiled):
        if not isinstance(criterion, dict):
            continue
        identifier = criterion.get("id")
        if isinstance(identifier, (dict, list)) and has_tasks:
            # The compiler tests membership in the assignment set.
            invalid.add("acceptance-id")
        if not isinstance(identifier, str) or identifier not in owners:
            continue
        owner = "" if shared else next(iter(owners[identifier]))
        position = positions.get(owner, 0)
        criteria[identifier].setdefault("compiled", []).append({"position": position, "criterion": criterion})
        positions[owner] = position + 1


def _obligation_routes(manifest: dict[str, Any], typed: bool, invalid: set[str]) -> dict[str, dict[str, Any]]:
    routes: dict[str, dict[str, Any]] = {category: {} for category in _OBLIGATION_FIELDS}
    evidence_error = "typed-evidence-route" if typed else "evidence-route"
    seen: set[str] = set()
    for workstream in _list(manifest.get("workstreams")):
        task = _object(workstream)
        task_id = _obligation_task_id(task, seen, typed, evidence_error, invalid)
        if task_id is None:
            continue
        seen.add(task_id)
        owner = canonical_digest(task_id)
        required = canonical_digest(task.get("required", True))
        for category, field in _OBLIGATION_FIELDS.items():
            reason = evidence_error if category == "evidence" else "acceptance-route"
            strict = typed and category == "evidence"
            positions = _link_positions(task.get(field, None if strict else []), reason, invalid, typed=strict)
            if (
                strict
                and positions
                and (not _typed_evidence_id(task_id) or any(len(indices) > 1 for indices in positions.values()))
            ):
                invalid.add(reason)
            for identifier, indices in positions.items():
                links = routes[category].setdefault(identifier, {}).setdefault("workstreams", {})
                links[owner] = {"positions": indices, "requiredDigest": required}

        _add_planned_obligation_routes(task, owner, required, routes, evidence_error, invalid)
    return routes


def _obligation_task_id(
    task: dict[str, Any],
    seen: set[str],
    typed: bool,
    evidence_error: str,
    invalid: set[str],
) -> str | None:
    task_id = task.get("id")
    if not isinstance(task_id, str) or not task_id or task_id in seen:
        if typed or "evidenceIds" in task or "plannedItems" in task:
            invalid.add(evidence_error)
        if "acceptanceIds" in task or "plannedItems" in task:
            invalid.add("acceptance-route")
        return None
    return task_id


def _add_planned_obligation_routes(
    task: dict[str, Any],
    owner: str,
    required: str,
    routes: dict[str, dict[str, Any]],
    evidence_error: str,
    invalid: set[str],
) -> None:
    for index, planned in enumerate(_list(task.get("plannedItems"))):
        item = _object(planned)
        acceptance = _link_positions(item.get("acceptanceIds", []), "acceptance-route", invalid)
        evidence = _link_positions(item.get("evidenceIds", []), evidence_error, invalid)
        if not (acceptance or evidence):
            continue
        if "id" in item and not isinstance(item["id"], str):
            if acceptance:
                invalid.add("acceptance-route")
            if evidence:
                invalid.add(evidence_error)
            continue
        # All links share the item identity and command inventory.
        item_digest = canonical_digest({key: item[key] for key in ("id", "validationCommands") if key in item})
        for category, positions in (("acceptance", acceptance), ("evidence", evidence)):
            for identifier, indices in positions.items():
                links = routes[category].setdefault(identifier, {}).setdefault("plannedItems", {})
                links.setdefault(owner, []).append(
                    {"index": index, "positions": indices, "itemDigest": item_digest, "requiredDigest": required}
                )


def _link_positions(value: Any, reason: str, invalid: set[str], *, typed: bool = False) -> dict[str, list[int]]:
    positions: dict[str, list[int]] = {}
    if not isinstance(value, list):
        invalid.add(reason)
        return positions
    for index, identifier in enumerate(value):
        if isinstance(identifier, str) and (not typed or _typed_evidence_id(identifier)):
            positions.setdefault(identifier, []).append(index)
        else:
            invalid.add(reason)
    return positions


def _typed_evidence_id(value: str) -> bool:
    # The native evidence receipt bounds IDs by UTF-8 bytes.
    return 1 <= len(value.encode("utf-8")) <= 128


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _budgets(manifest: dict[str, Any]) -> dict[str, Any]:
    # Keep ordinary budgetPolicy IDs and values. Escape preexisting keys that
    # fall in a reserved namespace, including the escape prefix itself.
    policy = _object(manifest.get("budgetPolicy"))
    result = {
        f"budgetPolicy.{key}" if key in _LEGACY_BUDGET_IDS or key.startswith(_BUDGET_ID_PREFIXES) else key: value
        for key, value in policy.items()
    }
    legacy = manifest.get("schemaVersion") != MANIFEST_SCHEMA
    sections = {section: manifest.get(section) for section in _BUDGET_SECTIONS}
    if legacy:
        validation = _object(manifest.get("validation"))
        sections.update({section: manifest.get(section) for section in _LEGACY_BUDGET_SECTIONS})
        sections.update({f"validation.{field}": validation.get(field) for field in _LEGACY_VALIDATION_BUDGET_SECTIONS})
        if not isinstance(manifest.get("budgetPolicy"), dict):
            sections["budgetPolicy"] = manifest.get("budgetPolicy")
    for section, value in sections.items():
        value = _budget_values(value)
        if isinstance(value, dict):
            result.update({f"{section}.{key}": field for key, field in value.items()})
        elif legacy and value not in (None, [], ""):
            result[section] = value
    for section, fields in (
        ("orchestration", ORCHESTRATION_FIELDS),
        ("contextCheckpointPolicy", _CHECKPOINT_POLICY_FIELDS),
    ):
        result.update(
            {f"{section}.{key}": value for key, value in _object(manifest.get(section)).items() if key in fields}
        )
    return result


def _budget_values(value: Any) -> Any:
    if isinstance(value, dict):
        fields = {}
        for key, field in value.items():
            if key in _BUDGET_DOCUMENTATION_FIELDS:
                continue
            projected = _budget_values(field)
            # Empty named containers declare no limits, including containers
            # introduced solely to hold documentation.
            if isinstance(projected, (dict, list)) and not projected:
                continue
            fields[key] = projected
        return fields
    if isinstance(value, list):
        result = []
        for item in value:
            projected = _budget_values(item)
            # Empty and documentation-only containers carry no limits.
            if isinstance(projected, (dict, list)) and not projected:
                continue
            result.append(projected)
        return result
    return value


def _risk_projection(manifest: dict[str, Any]) -> dict[str, Any]:
    specification = _object(manifest.get("specification"))
    return {
        "tier": specification.get("tier"),
        "tierResolutionRequest": specification.get("tierResolutionRequest"),
        "securityFlags": manifest.get("securityGates", []),
    }


def _gate_projection(manifest: dict[str, Any]) -> dict[str, Any]:
    validation = _object(manifest.get("validation"))
    return {
        "securityGates": manifest.get("securityGates", []),
        "finalAuditGates": manifest.get("finalAuditGates", []),
        "commands": validation.get("commands", []),
    }


def _documentation_projection(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "planFiles": manifest.get("planFiles", []),
        "developerOverview": manifest.get("developerOverview"),
        "source": _object(manifest.get("specification")).get("source"),
    }


def _language_projection(language: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(language, dict):
        return {}
    return _indexed(language.get("terms"), "termId")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _identity(manifest: dict[str, Any], digest: str) -> dict[str, Any]:
    base = _object(manifest.get("baseRevision"))
    return {
        "packageId": _package_id(manifest),
        "planRevision": manifest.get("planRevision"),
        "status": manifest.get("status"),
        "planDigest": digest,
        "baseRevision": {"ref": base.get("ref"), "sha": base.get("sha")},
    }


def _check_snapshot(snapshot: Any, expected_digest: str, side: str, blockers: list[dict[str, Any]]) -> None:
    if snapshot is None:
        return
    if not isinstance(snapshot, dict) or snapshot.get("sourceDigest") != expected_digest:
        blockers.append({"code": "plan-delta-snapshot-source-mismatch", "side": side})


def _check_lock(lock: Any, expected_digest: str, side: str, blockers: list[dict[str, Any]]) -> None:
    if lock is None:
        return
    if not isinstance(lock, dict) or lock.get("manifestHash") != expected_digest:
        blockers.append({"code": "plan-delta-lock-source-mismatch", "side": side})


def _has_changes(change: dict[str, Any]) -> bool:
    return bool(change.get("added") or change.get("removed") or change.get("changed"))


def _package_id(manifest: dict[str, Any]) -> str | None:
    package = _object(manifest.get("package"))
    value = package.get("id")
    return value if isinstance(value, str) and value else None
