"""Tiering, specification, planning, and task-packet CLI handlers."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from agent_lifecycle.audit.review_packet import prepare_review_packet
from agent_lifecycle.cli.bash_preflight import check_bash, cli_deadline
from agent_lifecycle.cli.compact_plan_commands import compact_package_profiles, compact_plan_command
from agent_lifecycle.cli.plan_lock_commands import (
    create_reviewed_plan_lock,
    prepare_freeze_candidate,
    prepare_review_preflight,
)
from agent_lifecycle.cli.plan_scaffold_commands import create_plan_scaffold
from agent_lifecycle.compiler import build_phase_packet, compile_small_model_packets, compile_task_packets
from agent_lifecycle.contracts import (
    LifecycleError,
    canonical_digest,
    read_json_object,
    write_json_create,
)
from agent_lifecycle.contracts.finding_check_schemas import (
    validate_finding_check_binding,
    validate_finding_check_evidence,
    validate_finding_check_proposal,
)
from agent_lifecycle.contracts.phase_packet_schemas import PLANNING_HANDOFF_PAYLOAD_SCHEMA
from agent_lifecycle.contracts.review_input_types import ReviewPacketRequest
from agent_lifecycle.freeze import verify_plan_lock
from agent_lifecycle.planning import (
    build_plan_delta,
    build_plan_snapshot,
    load_plan_completeness_profile,
    reconcile_plan_snapshot,
    render_plan_handoff,
    require_reconciliation_pass,
    require_repository_references_pass,
    resolve_sdd_tier,
    validate_acceptance_checklist,
    validate_plan_completeness,
    validate_plan_delta,
    validate_plan_manifest,
    validate_repository_references,
)
from agent_lifecycle.planning.manifest_contract import plan_artifact_root_diagnostics, remediation_policy_summary
from agent_lifecycle.planning.verification import (
    build_plan_verification,
    load_verification_inputs,
    require_plan_verification_pass,
)
from agent_lifecycle.policy.proposals import accept_finding_check_proposal, build_finding_check_proposal
from agent_lifecycle.specification import (
    build_completion_gate_receipt,
    validate_specification,
)
from agent_lifecycle.workflow.adoption_paths import revision_outputs
from agent_lifecycle.workflow.artifact_builders import (
    artifact_summary,
    build_authored_artifact,
    create_artifact,
    inspect_artifact,
)
from agent_lifecycle.workflow.artifacts import build_finding_check_evidence_artifact
from agent_lifecycle.workflow.state import load_state


def dispatch_planning(args: argparse.Namespace) -> dict[str, Any]:
    """Dispatch plan- and task-oriented command groups."""
    if args.command == "tier":
        return _dispatch_tier(args)
    if args.command == "specification":
        return _dispatch_specification(args)
    if args.command == "plan":
        token = cli_deadline.set(getattr(args, "bash_deadline", None))
        try:
            return _dispatch_plan_with_preflight(args)
        finally:
            cli_deadline.reset(token)
    if args.command == "task":
        return _dispatch_task(args)
    raise LifecycleError("command-not-implemented", "planning command is not implemented")


def _dispatch_plan_with_preflight(args: argparse.Namespace) -> dict[str, Any]:
    if args.plan_command == "review-preflight":
        return prepare_review_preflight(
            manifest_path=args.manifest,
            preparation_path=args.preparation,
            packet_path=args.packet,
            request_path=args.request,
            output_path=args.out,
            repository_root=Path(args.repository_root),
        )
    return _dispatch_plan(args)


def _dispatch_tier(args: argparse.Namespace) -> dict[str, Any]:
    if args.tier_command == "resolve":
        return resolve_sdd_tier(read_json_object(Path(args.request), label="tier request"))
    raise LifecycleError("command-not-implemented", "tier command is not implemented")


def _dispatch_specification(args: argparse.Namespace) -> dict[str, Any]:
    if args.specification_command == "check":
        return validate_specification(read_json_object(Path(args.specification), label="specification"))
    if args.specification_command == "completion-gate":
        gate_input = read_json_object(Path(args.input), label="completion gate input") if args.input else {}
        payload = build_completion_gate_receipt(
            state=load_state(Path(args.state)),
            final_audit=read_json_object(Path(args.final_audit), label="final audit") if args.final_audit else None,
            follow_up_register=(
                read_json_object(Path(args.follow_up_register), label="follow-up register")
                if args.follow_up_register
                else None
            ),
            validation_results=gate_input.get("validationResults", []),
            required_validation_ids=gate_input.get("requiredValidationIds", []),
            follow_up_candidates=gate_input.get("followUpCandidates", []),
            regression_signals=gate_input.get("regressionSignals", []),
            risk_flags=gate_input.get("riskFlags", []),
            split_candidates=gate_input.get("splitCandidates", []),
            verifier_id=args.verifier,
        )
        if args.out:
            write_json_create(Path(args.out), payload)
        return payload
    raise LifecycleError("command-not-implemented", "specification command is not implemented")


def _dispatch_plan(args: argparse.Namespace) -> dict[str, Any]:
    if args.plan_command == "scaffold":
        return create_plan_scaffold(
            out=args.out,
            artifact_root=args.artifact_root,
            repository_root=Path(args.repository_root),
            author=args.author,
            owner=args.owner,
            base_ref=args.base_ref,
            base_sha=args.base_sha,
            remediation_mode=args.remediation_mode,
            max_task_attempts=args.max_task_attempts,
        )
    if args.plan_command == "package-profiles":
        return compact_package_profiles()
    if args.plan_command in {"compact-compile", "compact-explain"}:
        return compact_plan_command(
            input_path=args.input,
            output_path=getattr(args, "out", None),
            repository_root=Path(args.repository_root),
            explain=args.plan_command == "compact-explain",
        )
    if args.plan_command == "freeze-prepare":
        return prepare_freeze_candidate(
            manifest_path=args.manifest,
            output_path=args.out,
            repository_root=Path(args.repository_root),
        )
    if args.plan_command == "lock-create":
        return create_reviewed_plan_lock(
            manifest_path=args.manifest,
            review_path=args.review,
            review_preflight_path=args.review_preflight,
            repository_root=Path(args.repository_root),
        )
    if args.plan_command == "check":
        return _check_plan(args)
    if args.plan_command == "completeness-check":
        manifest = read_json_object(Path(args.manifest), label="plan manifest")
        profile = load_plan_completeness_profile(Path(args.profile)) if args.profile else None
        payload = validate_plan_completeness(manifest, profile=profile)
        if args.out:
            write_json_create(Path(args.out), payload)
        return payload
    if args.plan_command == "verify":
        return _verify_plan(args)
    if args.plan_command == "acceptance-check":
        manifest_path = Path(args.manifest)
        acceptance_path = Path(args.acceptance)
        return validate_acceptance_checklist(
            read_json_object(manifest_path, label="plan manifest"),
            acceptance_path.read_text(encoding="utf-8"),
        )
    if args.plan_command == "refs-check":
        manifest = read_json_object(Path(args.manifest), label="plan manifest")
        return require_repository_references_pass(validate_repository_references(manifest))
    if args.plan_command == "snapshot":
        manifest = read_json_object(Path(args.manifest), label="plan manifest")
        payload = build_plan_snapshot(manifest)
        if args.out:
            write_json_create(Path(args.out), payload)
        return payload
    if args.plan_command == "reconcile":
        manifest = read_json_object(Path(args.manifest), label="plan manifest")
        snapshot = read_json_object(Path(args.snapshot), label="plan snapshot")
        return require_reconciliation_pass(reconcile_plan_snapshot(snapshot, manifest))
    if args.plan_command == "handoff":
        return _plan_handoff(args)
    if args.plan_command == "delta":

        def read(value: str | None, label: str) -> dict[str, Any] | None:
            return read_json_object(Path(value), label=label) if value else None

        before = read(args.before, "before plan")
        after = read(args.after, "after plan")
        if before is None or after is None:
            raise LifecycleError("plan-delta-input-required", "before and after plans are required")
        payload = build_plan_delta(
            before,
            after,
            before_snapshot=read(args.before_snapshot, "before plan snapshot"),
            after_snapshot=read(args.after_snapshot, "after plan snapshot"),
            before_lock=read(args.before_lock, "before plan lock"),
            after_lock=read(args.after_lock, "after plan lock"),
            principles=read(args.principles, "project principles"),
            language_before=read(args.language_before, "before project domain language"),
            language_after=read(args.language_after, "after project domain language"),
        )
        if args.out:
            write_json_create(Path(args.out), payload)
        return payload
    if args.plan_command == "review-packet":
        return _plan_review_packet(args)
    if args.plan_command in {"delta-check", "delta-validate"}:
        payload = validate_plan_delta(read_json_object(Path(args.delta), label="plan delta"))
        if args.out:
            write_json_create(Path(args.out), payload)
        return payload
    if args.plan_command == "finding-check":
        return _dispatch_finding_check(args)
    raise LifecycleError("command-not-implemented", "plan command is not implemented")


def _plan_handoff(args: argparse.Namespace) -> dict[str, Any]:
    manifest = read_json_object(Path(args.manifest), label="plan manifest")
    handoff_snapshot = read_json_object(Path(args.snapshot), label="plan snapshot") if args.snapshot else None
    payload = render_plan_handoff(
        manifest,
        snapshot=handoff_snapshot,
        max_workstreams=args.max_workstreams,
        target_tokens=args.target_tokens,
    )
    if payload.get("status") != "PASS":
        raise LifecycleError(
            "plan-handoff-render-failed",
            "plan handoff did not fit the requested limits",
            {"handoff": payload},
        )
    if args.out:
        write_json_create(Path(args.out), payload)
    if args.phase_packet_out:
        if not args.snapshot or not args.lock:
            raise LifecycleError(
                "phase-packet-required-fact-missing",
                "plan handoff phase packet requires --snapshot and --lock",
            )
        lock = read_json_object(Path(args.lock), label="plan lock")
        verify_plan_lock(manifest, lock)
        packet = _build_planning_handoff_phase_packet(
            manifest,
            lock,
            handoff_snapshot,
            selected_workstream_ids=[
                item["id"]
                for item in payload.get("workstreams", [])
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            ],
        )
        write_json_create(Path(args.phase_packet_out), packet)
    return payload


def _plan_review_packet(args: argparse.Namespace) -> dict[str, Any]:
    """Adapt CLI values to the shared review-packet service."""
    request = ReviewPacketRequest(
        manifest=args.manifest,
        baseline=args.baseline,
        max_bytes=args.max_bytes,
        out=args.out,
        subject_out=args.subject_out,
    )
    return prepare_review_packet(Path(args.repository_root), request)


def _check_plan(args: argparse.Namespace) -> dict[str, Any]:
    manifest = read_json_object(Path(args.manifest), label="plan manifest")
    lock = read_json_object(Path(args.lock), label="plan lock") if args.lock else None
    completeness_profile = (
        load_plan_completeness_profile(Path(args.completeness_profile)) if args.completeness_profile else None
    )
    try:
        result = validate_plan_manifest(manifest, require_completeness=True, completeness_profile=completeness_profile)
    except LifecycleError as exc:
        if exc.code == "plan-completeness-failed":
            validation = exc.details["validation"]
            raise LifecycleError(
                exc.code, exc.message, {**exc.details, **_completeness_projection(validation)}
            ) from None
        raise
    policy = remediation_policy_summary(manifest)
    if policy.get("remediationMode") in ("ask", "bounded-auto"):
        warning = _evidence_path_warning(manifest, policy["maxTaskAttempts"])
        if warning:
            policy["warning"] = warning
    payload = {
        "schemaVersion": "agent-plan-check.v1",
        **(
            {"revisionOutputs": revision_outputs(manifest, args.previous_state)}
            if args.previous_state is not None
            else {}
        ),
        "remediationPolicy": policy,
        "manifest": result,
        "lock": verify_plan_lock(manifest, lock) if lock else None,
        **_completeness_projection(result["completeness"]),
    }
    diagnostics = plan_artifact_root_diagnostics(manifest)
    if diagnostics:
        payload["diagnostics"] = diagnostics
    return payload


def _evidence_path_warning(manifest: dict[str, Any], attempts: int) -> dict[str, Any] | None:
    """Show the first potential collision, including on case-insensitive filesystems."""
    acceptance = manifest.get("acceptance")
    entries = acceptance.get("evidence") if isinstance(acceptance, dict) else None
    if not isinstance(entries, list):
        return None
    paths = {
        entry["id"]: entry["artifactPath"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("artifactPath"), str)
    }
    seen: dict[str, dict[str, Any]] = {}
    for task in manifest["workstreams"]:
        ids = task.get("evidenceIds")
        if not isinstance(ids, list):
            continue
        for key in ids:
            template = paths.get(key) if isinstance(key, str) else None
            if not template:
                continue
            for attempt in range(1, attempts + 1):
                path = template.replace("{attempt}", str(attempt)).casefold()
                current = {"taskId": task["id"], "evidenceId": key, "attempt": attempt}
                if path in seen:
                    return {
                        "code": "evidence-path-collision",
                        "first": seen[path],
                        "second": current,
                        "hint": "Use distinct paths per task and evidence ID, with an attempt-{attempt}/ directory. "
                        "Paths are compared without regard to case.",
                    }
                seen[path] = current
    return None


def _completeness_projection(validation: dict[str, Any]) -> dict[str, Any]:
    return {"requiredChecks": validation["requiredChecks"], "blockers": validation["blockers"]}


def _verify_plan(args: argparse.Namespace) -> dict[str, Any]:
    if args.compact and not args.out:
        raise LifecycleError("plan-compact-output-required", "Compact display requires --out for the full receipt")
    manifest_path = Path(args.manifest)
    manifest, lock, markdown, state, package_root = load_verification_inputs(
        manifest_path=manifest_path,
        lock_path=Path(args.lock) if args.lock else None,
        acceptance_path=Path(args.acceptance) if args.acceptance else None,
        state_path=Path(args.state) if args.state else None,
        package_root=Path(args.package_root) if args.package_root else None,
    )
    payload = build_plan_verification(
        manifest,
        manifest_path=manifest_path,
        lock=lock,
        acceptance_markdown=markdown,
        workflow_state=state,
        repository_root=Path(args.repository_root),
        package_root=package_root,
    )
    if payload["status"] == "PASS" and manifest.get("status") in ("DRAFT", "REOPENED"):
        check_bash(Path(args.repository_root).resolve(), manifest)
    output_path = args.out or args.evidence
    if output_path:
        write_json_create(Path(output_path), payload)
    require_plan_verification_pass(payload)
    return artifact_summary(Path(output_path), payload) if args.compact else payload


def _build_planning_handoff_phase_packet(
    manifest: dict[str, Any],
    lock: dict[str, Any],
    snapshot: dict[str, Any] | None,
    *,
    selected_workstream_ids: list[str],
) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        raise LifecycleError("phase-packet-required-fact-missing", "plan handoff snapshot is required")
    all_workstreams = [item for item in manifest.get("workstreams", []) if isinstance(item, dict)]
    by_id = {item.get("id"): item for item in all_workstreams if isinstance(item.get("id"), str)}
    selected: list[dict[str, Any]] = []
    for workstream_id in selected_workstream_ids:
        workstream = by_id.get(workstream_id)
        if not isinstance(workstream, dict):
            raise LifecycleError(
                "phase-packet-required-fact-missing",
                "plan handoff selected an unknown workstream",
                {"workstreamId": workstream_id},
            )
        acceptance = _phase_acceptance(manifest, workstream)
        evidence = _phase_evidence(workstream)
        selected.append(
            {
                "id": workstream_id,
                "dependsOn": _string_list(workstream.get("dependsOn")),
                "writes": _string_list(workstream.get("writes")),
                "readOnly": _scope_list(manifest, workstream, "readOnly"),
                "forbiddenWrites": _scope_list(manifest, workstream, "forbiddenWrites"),
                "acceptanceCriteria": acceptance,
                "evidenceRequirements": evidence,
                "activeBlockerIds": _string_list(workstream.get("activeBlockerIds")),
            }
        )
    payload = {
        "schemaVersion": PLANNING_HANDOFF_PAYLOAD_SCHEMA,
        "workstreams": selected,
        "dependencyEdges": [
            {"from": dependency, "to": item["id"]} for item in selected for dependency in item["dependsOn"]
        ],
    }
    base_revision = manifest.get("baseRevision")
    source_revision = None
    if isinstance(base_revision, dict):
        source_revision = base_revision.get("sha") or base_revision.get("ref")
    if not isinstance(source_revision, str) or not source_revision:
        source_revision = snapshot.get("sourceDigest")
    if not isinstance(source_revision, str) or not source_revision:
        raise LifecycleError("phase-packet-required-fact-missing", "plan handoff source revision is required")
    acceptance = [criterion for item in selected for criterion in item["acceptanceCriteria"]]
    evidence = [requirement for item in selected for requirement in item["evidenceRequirements"]]
    blockers = [blocker for item in selected for blocker in item["activeBlockerIds"]]
    scopes = [
        {
            "id": item["id"],
            "writes": item["writes"],
            "readOnly": item["readOnly"],
            "forbiddenWrites": item["forbiddenWrites"],
        }
        for item in selected
    ]
    return build_phase_packet(
        purpose="PLANNING_HANDOFF",
        payload=payload,
        plan_digest=canonical_digest(manifest),
        plan_lock_digest=canonical_digest(lock),
        state_revision=None,
        source_revision=source_revision,
        write_scope_digest=canonical_digest(scopes),
        acceptance_digest=canonical_digest(acceptance),
        evidence_digest=canonical_digest(evidence),
        active_blocker_ids=blockers,
    )


def _phase_acceptance(manifest: dict[str, Any], workstream: dict[str, Any]) -> list[dict[str, Any]]:
    acceptance = manifest.get("acceptance")
    criteria = acceptance.get("criteria") if isinstance(acceptance, dict) else []
    criteria = criteria if isinstance(criteria, list) else []
    by_id = {item.get("id"): item for item in criteria if isinstance(item, dict) and isinstance(item.get("id"), str)}
    return [dict(by_id.get(item, {"id": item})) for item in _string_list(workstream.get("acceptanceIds"))]


def _phase_evidence(workstream: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"id": item, "required": True} for item in _string_list(workstream.get("evidenceIds"))]


def _scope_list(manifest: dict[str, Any], workstream: dict[str, Any], field: str) -> list[str]:
    return sorted(set(_string_list(manifest.get(field)) + _string_list(workstream.get(field))))


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted({item for item in value if isinstance(item, str) and item})


def _dispatch_finding_check(args: argparse.Namespace) -> dict[str, Any]:
    def read(path: str, label: str) -> dict[str, Any]:
        return read_json_object(Path(path), label=label)

    if args.finding_check_command == "propose":
        payload = build_finding_check_proposal(
            finding=read(args.finding, "finding"),
            plan_delta=read(args.delta, "plan delta"),
            check_identity=read(args.check, "check identity"),
            owner=args.owner,
            scope=read(args.scope, "check scope"),
            source_revision=args.source_revision,
            expected_result=args.expected_result,
            proposal_id=args.proposal_id,
        )
    elif args.finding_check_command == "validate":
        if args.binding:
            payload = validate_finding_check_binding(read(args.binding, "finding-check binding"))
        elif args.proposal:
            payload = validate_finding_check_proposal(read(args.proposal, "finding-check proposal"))
        elif args.evidence:
            payload = validate_finding_check_evidence(read(args.evidence, "finding-check evidence"))
        else:
            raise LifecycleError("finding-check-input-required", "binding, proposal or evidence is required")
    elif args.finding_check_command == "accept":
        payload = accept_finding_check_proposal(
            read(args.proposal, "finding-check proposal"), read(args.authorization, "authorization")
        )
    elif args.finding_check_command == "evidence":
        payload = build_finding_check_evidence_artifact(
            read(args.binding, "finding-check binding"),
            result=args.result,
            source_revision=args.source_revision,
            evidence_ids=args.evidence_id,
        )
    elif args.finding_check_command == "transition":
        from agent_lifecycle.contracts.finding_check_schemas import transition_finding_check_binding

        payload = transition_finding_check_binding(
            read(args.binding, "finding-check binding"),
            args.target_status,
            authorization=read(args.authorization, "authorization"),
            evidence=read(args.evidence, "finding-check evidence") if args.evidence else None,
        )
    else:
        raise LifecycleError("command-not-implemented", "finding-check command is not implemented")
    if args.out:
        write_json_create(Path(args.out), payload)
    return payload


def _dispatch_task(args: argparse.Namespace) -> dict[str, Any]:
    if args.task_command == "artifact-create":
        value = build_authored_artifact(
            read_json_object(Path(args.input)),
            kind=args.kind,
            redact_advisory=args.redact_advisory,
            state_path=Path(args.state) if args.state and args.kind == "task-result" else None,
            state=read_json_object(Path(args.state)) if args.state and args.kind != "task-result" else None,
            task_id=args.task,
            repository_root=Path(args.repository_root),
        )
        try:
            return create_artifact(Path(args.out), value)
        except FileExistsError as exc:
            raise LifecycleError(
                "output-already-exists",
                "Artifact output already exists. Choose a separate output path for this attempt.",
            ) from exc
    if args.task_command == "artifact-inspect":
        return inspect_artifact(Path(args.input), max_display_bytes=args.max_display_bytes)
    if args.task_command == "compile":
        execution_strategy = (
            read_json_object(Path(args.strategy), label="execution strategy") if args.strategy else None
        )
        result = compile_task_packets(
            Path(args.manifest),
            out_dir=Path(args.out_dir) if args.out_dir else None,
            write=args.write,
            execution_strategy=execution_strategy,
        )
        return {"schemaVersion": "agent-task-packet-compile-result.v1", **result}
    if args.task_command == "compile-small":
        adaptive_decision = (
            read_json_object(Path(args.adaptive_decision), label="adaptive lifecycle decision")
            if args.adaptive_decision
            else None
        )
        execution_strategy = (
            read_json_object(Path(args.strategy), label="execution strategy") if args.strategy else None
        )
        result = compile_small_model_packets(
            Path(args.manifest),
            context_profile_path=Path(args.context_profile),
            out_dir=Path(args.out_dir) if args.out_dir else None,
            target_window=args.target_window,
            adaptive_decision=adaptive_decision,
            write=args.write,
            execution_strategy=execution_strategy,
        )
        if result["status"] != "PASS":
            raise LifecycleError(
                "small-model-packet-compile-failed",
                "small-model packet compilation failed",
                {"result": result},
            )
        return result
    raise LifecycleError("command-not-implemented", "task command is not implemented")
