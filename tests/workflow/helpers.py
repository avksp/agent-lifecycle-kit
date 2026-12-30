from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError  # noqa: E402
from agent_lifecycle.contracts import canonical_bytes, canonical_digest, write_json_create  # noqa: E402
from agent_lifecycle.contracts.operator_signature_schemas import operator_authority_marker
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V3, WORKFLOW_STATE_V7
from agent_lifecycle.workflow import (  # noqa: E402
    accept_task,
    adopt_plan,
    apply_budget_decision,
    block_run,
    check_lineage,
    commit_task_result,
    finalize_run,
    pause_for_external_action,
    pause_for_budget_decision,
    rework_task,
    resolve_blocker,
    resume_external_action,
    select_auto_budget_action,
    start_execution,
    start_task,
    status,
    validate_budget_exceeded_policy,
)


def _write_canonical_fixture(path: Path, value: dict) -> None:
    """Write the canonical JSON bytes required by reference-storage fixtures."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_bytes(value) + b"\n")


def _write_state(
    root: Path,
    *,
    phase: str,
    blocker: dict | None = None,
    max_attempts: int = 1,
    schema_version: str = WORKFLOW_STATE_V7,
) -> Path:
    """Write a canonical v7 fixture by default. Explicit v7 blockers must be typed."""

    if schema_version not in {WORKFLOW_STATE_V3, WORKFLOW_STATE_V7}:
        raise ValueError(f"unsupported fixture schema_version: {schema_version}")

    path = root / "run.state.json"
    state = {
        "schemaVersion": schema_version,
        "runId": "run",
        "packageId": "package",
        "planRevision": 1,
        "planDigest": "0" * 64,
        "sourceRevision": "source",
        "stateRevision": 1,
        "phase": phase,
        "runStartedAt": "2026-07-22T00:00:00Z",
        "authorization": {"required": False, "granted": True},
        "budgets": {
            "maxParallelTasks": 1,
            "maxTaskAttempts": max_attempts,
            "maxTaskWallSeconds": 3600,
        },
        "tasks": [
            {
                "id": "WS-01",
                "title": "Task",
                "owner": "worker",
                "status": "READY",
                "attempt": 0,
                "dependsOn": [],
                "writes": ["src"],
                "reviewer": "reviewer",
                "launchGate": "ready",
                "capabilityHints": [],
                "requiredTools": [],
                "contextRefs": [],
                "evidenceIds": [],
                "executionPolicy": {"network": "denied", "approvals": "none"},
                "required": True,
                "artifactPaths": {
                    "result": "work/WS-01/attempt-{attempt}/task-result.json",
                    "review": "work/WS-01/attempt-{attempt}/task-review.json",
                },
                "packet": {
                    "sha256": "1" * 64,
                },
            }
        ],
        "eventLog": "events.jsonl",
        "blocker": blocker,
    }
    if schema_version == WORKFLOW_STATE_V3:
        path.write_text(json.dumps(state), encoding="utf-8")
        return path

    policy = _operator_policy()
    state.update(
        {
            "startMode": "plan-only" if phase == "PLAN_ONLY" else "approval-required",
            "packageRoot": ".",
            "operationLedger": {},
            "priorSnapshots": [],
            "storage": {"schemaVersion": "agent-workflow-storage.v1", "root": "run.state.json.storage"},
            "operatorSignaturePolicy": policy,
            "operatorSignatureAuthority": operator_authority_marker(policy),
        }
    )
    task = state["tasks"][0]
    if phase == "PLAN_ONLY":
        state["authorization"]["granted"] = False
    elif phase in {"FINAL_AUDIT", "COMPLETE"}:
        task["status"] = "ACCEPTED"
    elif phase in {"WAITING_FOR_BUDGET_DECISION", "WAITING_FOR_EXTERNAL_ACTION"}:
        task.update(
            status="RUNNING",
            attempt=1,
            attemptStartedAt=state["runStartedAt"],
            attemptBaseRevision=state["sourceRevision"],
            attemptDeadlineAt="2026-07-22T01:00:00Z",
        )

    if phase == "BLOCKED" and blocker is None:
        state["blocker"] = {
            "code": "fixture-blocked",
            "reason": "fixture blocked run",
            "scope": "run",
            "recoveryRoute": "resolve-run",
        }
    elif phase == "WAITING_FOR_BUDGET_DECISION" and blocker is None:
        state["blocker"] = {
            "code": "budget-exceeded",
            "reason": "fixture budget decision",
            "scope": "task",
            "recoveryRoute": "budget-decision",
            "taskId": task["id"],
            "attempt": task["attempt"],
        }
    elif phase == "WAITING_FOR_EXTERNAL_ACTION":
        state["externalAction"] = {
            "actionId": "external-1",
            "reason": "fixture external action",
            "resumePhase": "RUNNING",
            "expectedReceiptPath": "external/receipt.json",
        }

    _write_canonical_fixture(path, state)
    return path


def _initialize_git_baseline(root: Path) -> str:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "tests@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "ALK Tests"], cwd=root, check=True)
    (root / ".gitignore").write_text("run.state.json\nevents.jsonl\nwork/\n", encoding="utf-8")
    source = root / "src/example.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "src/example.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture baseline"], cwd=root, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _initialize_managed_git_state(
    root: Path, state_path: Path, *, max_attempts: int = 2, linked: bool = False, descriptor: dict | None = None
) -> str:
    """Turn a lightweight workflow fixture into a managed Git-backed state."""

    revision = _initialize_git_baseline(root)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["sourceRevision"] = revision
    state["budgets"]["remediationMode"] = "ask"
    state["budgets"]["maxTaskAttempts"] = max_attempts
    plan_root = "work/managed-fixture"
    manifest = {
        "schemaVersion": "agent-plan-manifest.v1",
        "status": "FROZEN",
        "planRevision": state["planRevision"],
        "package": {"id": state["packageId"], "planArtifactRoot": plan_root, "artifactRoot": "work"},
        "specification": {"tier": "S1", "requirements": [{"id": "REQ-MANAGED", "description": "Managed fixture work"}]},
        "acceptance": {
            "criteria": [{"id": "AC-MANAGED", "requirementIds": ["REQ-MANAGED"], "evidenceIds": ["EV-MANAGED"]}]
        },
        "validation": {"commands": ["python -m unittest"], "extraEvidence": ["EV-MANAGED"]},
        "releaseImpact": "Non-release managed workflow fixture.",
        "workstreams": [
            {"id": task["id"], "owner": task["owner"], "writes": task["writes"], "dependsOn": task["dependsOn"]}
            for task in state["tasks"]
        ],
    }
    if descriptor is not None:
        manifest["validation"]["commands"] = ["python3 -m unittest"]
        ids = state["tasks"][0].get("evidenceIds") or ["EV-MANAGED"]
        manifest["acceptance"]["criteria"][0]["evidenceIds"] = ids
        manifest["validation"]["extraEvidence"] = ids
        manifest["acceptance"]["evidence"] = [
            {"id": key, "artifactPath": f"work/{key}.json", "validation": descriptor} for key in ids
        ]
        manifest["workstreams"][0]["evidenceIds"] = ids
        state["tasks"][0]["evidenceIds"] = ids
    if linked:
        gates = [{**gate, "appliesTo": [task["id"]]} for task in state["tasks"] for gate in task.get("controllerGates", [])]
        if gates:
            manifest["controllerGates"] = {"gates": gates}
        manifest["baseRevision"] = {"sha": revision}
        state["writePolicy"] = {"readOnly": [], "forbiddenWrites": [], "leadOwned": []}
    state["planDigest"] = canonical_digest(manifest)
    state["manifestPath"] = plan_root + "/plan.manifest.json"
    write_json_create(root / state["manifestPath"], manifest)
    lock_path = root / plan_root / "plan.lock.json"
    write_json_create(lock_path, {
        "schemaVersion": "agent-plan-lock.v1", "planRevision": state["planRevision"],
        "manifestHash": state["planDigest"],
    })
    state["packetSet"] = {
        "manifestDigest": state["planDigest"],
        "packetSetHash": canonical_digest({"packets": {t["id"]: t["packet"]["sha256"] for t in state["tasks"]}}),
        "planLockSha256": hashlib.sha256(lock_path.read_bytes()).hexdigest(),
    }
    state["tasks"][0].setdefault("attemptHistory", [])
    state["tasks"][0].setdefault("remediationFindingIds", [])
    if state["schemaVersion"] == WORKFLOW_STATE_V7:
        _write_canonical_fixture(state_path, state)
    else:
        state_path.write_text(json.dumps(state), encoding="utf-8")
    return revision


def _bind_managed_git_fixture(root: Path, state: dict, manifest: dict) -> None:
    from agent_lifecycle.compiler.task_packets import _index, _packet, _packet_record

    digest = canonical_digest(manifest)
    state["planDigest"] = digest
    manifest_path = root / state["manifestPath"]
    _write_canonical_fixture(manifest_path, manifest)
    lock_path = root / manifest["package"]["planArtifactRoot"] / "plan.lock.json"
    lock = json.loads(lock_path.read_bytes())
    _write_canonical_fixture(lock_path, {**lock, "manifestHash": digest})
    directory = Path(manifest["package"]["artifactRoot"]) / "workflow" / "task-packets"
    records = []
    for task, workstream in zip(state["tasks"], manifest["workstreams"], strict=True):
        packet = _packet(manifest, digest, workstream, execution_strategy=None)
        task["packet"] = record = _packet_record(directory, packet)
        _write_canonical_fixture(root / record["path"], packet)
        records.append(record)
    index = _index(manifest, digest, directory, records)
    index_path = directory / "index.json"
    _write_canonical_fixture(root / index_path, index)
    state["packetSet"] = {
        "path": index_path.as_posix(),
        "sha256": canonical_digest(index),
        "bytes": (root / index_path).stat().st_size,
        "manifestDigest": digest,
        "packetSetHash": index["packetSetHash"],
        "planLockSha256": hashlib.sha256(lock_path.read_bytes()).hexdigest(),
    }


def _fresh_result(root: Path, state_path: Path, *, attempt: int) -> dict:
    from agent_lifecycle.changesets import capture_task_change_set

    state = json.loads(state_path.read_text(encoding="utf-8"))
    task = state["tasks"][0]
    evidence = capture_task_change_set(root, baseline=state["sourceRevision"], write_paths=task.get("writes", []))
    result = _result(attempt=attempt)
    result["sourceRevision"] = state["sourceRevision"]
    result["planDigest"] = state["planDigest"]
    result["changedFiles"] = evidence["changedFiles"]
    result["changeSet"] = {
        "schemaVersion": "agent-task-change-set-claim.v1",
        **{key: evidence[key] for key in ("provider", "baselineSha", "fileSetHash", "diffHash", "snapshotHash")},
    }
    result["itemOutcomes"][0]["changedFiles"] = evidence["changedFiles"]
    return result


def _add_gate(state_path: Path, gate: dict) -> None:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["tasks"][0].setdefault("controllerGateReceipts", [])
    state["tasks"][0]["controllerGates"] = [gate]
    state_path.write_text(json.dumps(state), encoding="utf-8")


def _set_task_model_route(state_path: Path, route: dict) -> None:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["tasks"][0]["modelRoute"] = route
    if state["schemaVersion"] == WORKFLOW_STATE_V7:
        _write_canonical_fixture(state_path, state)
    else:
        state_path.write_text(json.dumps(state), encoding="utf-8")


def _gate(gate_id: str, phases: list[str]) -> dict:
    return {
        "id": gate_id,
        "phases": phases,
        "receiptPath": "gates/{gateId}/{taskId}/attempt-{attempt}/{phase}-{operationId}.json",
        "maxAgeSeconds": 7200,
        "attestationRequired": True,
        "dependsOnGateIds": [],
    }


def _write_gate_receipt(
    root: Path,
    gate: dict,
    *,
    phase: str,
    operation_id: str,
    attempt: int,
) -> None:
    path = _gate_receipt_path(gate, phase=phase, operation_id=operation_id, attempt=attempt)
    write_json_create(root / path, _gate_receipt(gate, phase=phase, operation_id=operation_id, attempt=attempt))


def _gate_receipt_path(gate: dict, *, phase: str, operation_id: str, attempt: int) -> str:
    return (
        str(gate["receiptPath"])
        .replace("{gateId}", gate["id"])
        .replace("{taskId}", "WS-01")
        .replace("{attempt}", str(attempt))
        .replace("{phase}", phase)
        .replace("{operationId}", operation_id)
    )


def _gate_receipt(gate: dict, *, phase: str, operation_id: str, attempt: int) -> dict:
    return {
        "schemaVersion": "agent-controller-gate-receipt.v1",
        "gateId": gate["id"],
        "runId": "run",
        "packageId": "package",
        "taskId": "WS-01",
        "attempt": attempt,
        "phase": phase,
        "operationId": operation_id,
        "planDigest": "0" * 64,
        "sourceRevision": "source",
        "verdict": "PASS",
        "generatedAt": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "attestation": {
            "schemaVersion": "agent-controller-gate-attestation.v1",
            "claimsDigest": "a" * 64,
            "subjectDigest": "b" * 64,
            "scopeDigest": "c" * 64,
            "authorityDigest": "d" * 64,
            "signature": "signature",
        },
    }


try:
    from .plan_helpers import _operator_policy, _plan_manifest, _plan_review_block, _write_plan_bundle
except ImportError:
    from plan_helpers import _operator_policy, _plan_manifest, _plan_review_block, _write_plan_bundle


def _model_route() -> dict:
    return {
        "schemaVersion": "agent-lifecycle-model-route-decision.v1",
        "operationId": "route-WS-01",
        "phase": "task-implementation",
        "sddTier": "S1",
        "routingPolicy": "balanced",
        "modelClass": "standard-code",
        "allowedFallbackModelClasses": ["strong-reasoning"],
        "targetContextWindow": "8k",
        "criticalReview": False,
        "requiresUsageReceipt": True,
        "maxBillableTokens": 120000,
        "reasonCodes": ["tier-s1"],
        "requestDigest": "6" * 64,
        "profileDigest": "7" * 64,
        "decisionDigest": "4" * 64,
    }


def _model_usage_receipt(route: dict) -> dict:
    return {
        "schemaVersion": "agent-lifecycle-model-usage-receipt.v1",
        "operationId": route["operationId"],
        "runId": "run",
        "packageId": "package",
        "taskId": "WS-01",
        "attempt": 1,
        "planDigest": "0" * 64,
        "sourceRevision": "source",
        "host": "codex",
        "modelClass": route["modelClass"],
        "providerModelHash": "redacted-provider-model",
        "routeDecisionDigest": route["decisionDigest"],
        "usage": {
            "inputTokens": 100,
            "outputTokens": 20,
            "billableTokens": 120,
            "cumulativeContextBytes": 4096,
            "toolCalls": 1,
            "wallSeconds": 2,
        },
        "attestation": {
            "source": "host",
            "status": "ATTESTED",
        },
    }


def _budget_policy(*, mode: str) -> dict:
    policy = {
        "schemaVersion": "agent-lifecycle-budget-exceeded-policy.v1",
        "mode": mode,
        "allowedActions": ["reroute-cheaper", "reroute-stronger", "split-task", "abort"],
        "forbidDowngradeForCriticalReview": True,
        "maxAutoReroutesPerTask": 1,
        "budgetModes": {
            "metered": {
                "budgetCapUsd": 5.0,
            },
            "subscription": {
                "maxInvocations": 33,
                "maxBillableTokens": 1200000,
                "maxWallSeconds": 1800.0,
            },
            "local": {
                "maxInvocations": 33,
                "maxBillableTokens": 1200000,
                "maxWallSeconds": 1800.0,
            },
        },
    }
    if mode == "auto":
        policy["defaultAutoAction"] = "reroute-cheaper"
    return policy


def _pause_budget_overrun(
    root: Path,
    state_path: Path,
    *,
    route: dict | None = None,
    policy: dict | None = None,
) -> None:
    route = route or _model_route()
    _set_task_model_route(state_path, route)
    start_task(
        state_path,
        task_id="WS-01",
        operation_id="start-op",
        expected_revision=1,
        source_revision="source",
        reason="launch",
    )
    usage_path = "work/WS-01/attempt-1/model-usage-receipt.json"
    receipt = _model_usage_receipt(route)
    receipt["usage"]["billableTokens"] = route["maxBillableTokens"] + 1
    write_json_create(root / usage_path, receipt)
    policy_path = "budget-policy.json"
    write_json_create(root / policy_path, policy or _budget_policy(mode="manual"))
    pause_for_budget_decision(
        state_path,
        task_id="WS-01",
        operation_id="budget-op",
        expected_revision=2,
        source_revision="source",
        usage_receipt_path=usage_path,
        budget_policy_path=policy_path,
        decision_receipt_path="work/WS-01/attempt-1/budget-decision.json",
        reason="budget overrun",
    )


def _result(*, attempt: int) -> dict:
    return {
        "schemaVersion": "agent-task-result.v2",
        "runId": "run",
        "taskId": "WS-01",
        "attempt": attempt,
        "planDigest": "0" * 64,
        "sourceRevision": "source",
        "actor": "worker",
        "actorRunId": "worker-run",
        "surface": "test",
        "taskPacketHash": "1" * 64,
        "traceDigest": "2" * 64,
        "changedFiles": ["src/example.py"],
        "changeSet": {
            "provider": "git-worktree-v1",
            "baselineRef": "main",
            "baselineSha": "source",
            "fileSetHash": "3" * 64,
            "diffHash": "4" * 64,
            "snapshotHash": "5" * 64,
        },
        "commands": [],
        "itemOutcomes": [
            {
                "plannedItemId": "REQ-FOUNDATION",
                "status": "COMPLETE",
                "changedFiles": ["src/example.py"],
                "commandIds": [],
            }
        ],
        "summary": "done",
        "assumptions": [],
        "blocker": None,
        "contractChangeRequest": None,
    }


def _review(*, attempt: int, result_hash: str, plan_digest: str = "0" * 64) -> dict:
    return {
        "schemaVersion": "agent-task-review.v2",
        "reviewId": "review-1",
        "runId": "run",
        "taskId": "WS-01",
        "attempt": attempt,
        "planDigest": plan_digest,
        "resultHash": result_hash,
        "taskPacketHash": "1" * 64,
        "traceDigest": "2" * 64,
        "reviewer": {
            "id": "reviewer",
            "independent": True,
            "surface": "test",
            "runId": "review-run",
        },
        "reviewedAt": "2026-07-22T00:00:00Z",
        "verdict": "ACCEPTED",
        "itemReviews": [
            {
                "plannedItemId": "REQ-FOUNDATION",
                "verdict": "ACCEPTED",
                "findingIds": [],
            }
        ],
        "acceptanceChecks": [
            {
                "acceptanceId": "AC-FOUNDATION",
                "status": "PASS",
                "evidenceIds": ["EV-FOUNDATION"],
                "findingIds": [],
            }
        ],
        "findings": [],
        "summary": "accepted",
    }


def _apply_accepted_audit(state_path: Path, audit: dict, *, path: str = "final/final-audit.json", operation_id: str = "finalize-op") -> dict:
    """Bind the fixture audit to its run before testing the separate finalize operation."""
    from agent_lifecycle.workflow import apply_final_audit_outcome
    from tests.contracts.test_operator_signature import envelope

    state = json.loads(state_path.read_bytes())
    report = {**audit, **{key: state[key] for key in ("runId", "packageId", "sourceRevision")}}
    write_json_create(state_path.parent / path, report)
    apply_final_audit_outcome(
        state_path,
        operation_id="apply-accepted-audit",
        expected_revision=1,
        source_revision=state["sourceRevision"],
        final_audit_path=path,
        verdict="ACCEPTED",
        reason="independent fixture review",
    )
    updated = json.loads(state_path.read_bytes())
    write_json_create(
        state_path.parent / (path + ".operator-signature.json"),
        envelope(updated, "accept", operation_id=operation_id, subject=report),
    )
    return report


def _final_audit() -> dict:
    return {
        "schemaVersion": "agent-final-candidate-audit.v1",
        "status": "PASS",
        "semanticStatus": "READY_FOR_FINALIZATION",
        "planRevision": 1,
        "planDigest": "0" * 64,
        "productionPromotionClaimed": False,
        "completionSignal": _completion_signal("PASS"),
        "notAcceptedTasks": [],
        "missingReleaseEvidence": [],
        "findings": [],
    }


def _completion_signal(status: str) -> dict:
    signal = {
        "schemaVersion": "agent-completion-signal.v1",
        "runId": "run",
        "packageId": "package",
        "planRevision": 1,
        "planDigest": "0" * 64,
        "sourceRevision": "source",
        "status": status,
        "evidenceIds": ["EV-FINAL"],
        "verifier": {"id": "final-auditor", "independent": True},
        "completedAt": "2026-07-29T08:00:00Z",
    }
    if status == "WAIVED":
        signal["waiver"] = {
            "reason": "operator-owned external action remains",
            "approvedBy": "release-lead",
            "evidenceIds": ["EV-WAIVER"],
        }
    return signal


__all__ = [
    "LifecycleError",
    "accept_task",
    "adopt_plan",
    "apply_budget_decision",
    "block_run",
    "canonical_digest",
    "check_lineage",
    "commit_task_result",
    "finalize_run",
    "pause_for_budget_decision",
    "pause_for_external_action",
    "rework_task",
    "resolve_blocker",
    "resume_external_action",
    "select_auto_budget_action",
    "start_execution",
    "start_task",
    "status",
    "validate_budget_exceeded_policy",
    "write_json_create",
    *[name for name in globals() if name.startswith("_") and not name.startswith("__")],
]
