"""Receipt and authority helpers for the unified adapter start facade."""

from __future__ import annotations

from pathlib import Path
from sys import maxsize
from typing import Any

from agent_lifecycle.adapter_sessions.contracts import build_lifecycle_start_receipt
from agent_lifecycle.contracts import canonical_digest, sha256_hex
from agent_lifecycle.contracts.project_profile_schemas import GUIDED_ACTION_RECEIPT_SCHEMA
from agent_lifecycle.project.guidance import build_stage_guidance_projection


def _build_guided_action_receipt(
    base: dict[str, Any],
    *,
    effective: dict[str, Any],
    profile_path: Path | None,
    project_root: Path | None,
) -> dict[str, Any]:
    del profile_path
    base = _with_project_profile_digest(base, effective["effectiveProfileDigest"])
    stage = _guided_stage(base)
    stage_guidance = build_stage_guidance_projection(
        effective,
        stage=stage,
        project_root=project_root,
    )
    body = {
        "schemaVersion": GUIDED_ACTION_RECEIPT_SCHEMA,
        "status": base.get("status", "BLOCKED"),
        "startReceipt": base,
        "effectiveProfile": _effective_profile_summary(effective),
        "profileDigest": effective["effectiveProfileDigest"],
        "stageGuidance": stage_guidance,
        "nextAction": {
            "stage": stage,
            "type": base.get("action", "BLOCKED"),
            "status": base.get("status", "BLOCKED"),
            "requiresReview": bool(base.get("requiresReview")),
            "executionStarted": bool(base.get("executionStarted")),
            "lifecycleCoverageClaimed": bool(base.get("lifecycleCoverageClaimed")),
        },
        "blockers": _blocker_summaries(base.get("blockers")),
        "modelCallsStarted": False,
        "hostLaunchStarted": bool(base.get("hostLaunchStarted")),
        "productionPromotionClaimed": False,
    }
    return {**body, "receiptDigest": canonical_digest(body)}


def _with_project_profile_digest(receipt: dict[str, Any], digest: str) -> dict[str, Any]:
    """Attach the active profile identity without changing the legacy path."""

    if receipt.get("projectProfileDigest") == digest:
        return receipt
    body = {key: value for key, value in receipt.items() if key != "receiptDigest"}
    body["projectProfileDigest"] = digest
    return {**body, "receiptDigest": canonical_digest(body)}


def _guided_stage(base: dict[str, Any]) -> str:
    """Map the public start mode to the stable project-profile stage."""

    mode = base.get("requestedMode")
    stages: dict[str, str] = {
        "research": "research",
        "plan": "planning",
        "review": "review",
        "implement": "implementation",
    }
    return stages.get(mode, "intake") if isinstance(mode, str) else "intake"


def _effective_profile_summary(effective: dict[str, Any]) -> dict[str, Any]:
    """Keep the guided receipt bounded while retaining the resolved authority."""

    return {
        "schemaVersion": effective.get("schemaVersion"),
        "status": effective.get("status"),
        "profileId": effective.get("profileId"),
        "sourceProfileDigest": effective.get("sourceProfileDigest"),
        "defaultAdapter": effective.get("defaultAdapter"),
        "defaultMode": effective.get("defaultMode"),
        "defaultRisk": effective.get("defaultRisk"),
        "stages": effective.get("stages", {}),
        "authority": effective.get("authority", {}),
        "effectiveProfileDigest": effective.get("effectiveProfileDigest"),
    }


def _planning_launch_blocked_receipt(
    *,
    adapter_id: str,
    session_id: str,
    requested_mode: str,
    input_summary: dict[str, Any],
    code: str,
    message: str,
) -> dict[str, Any]:
    preparation = _planning_preparation(adapter_id)
    blocker = {"code": code, "message": message, **preparation}
    body = {
        "schemaVersion": "agent-planning-launch-receipt.v1",
        "status": "BLOCKED",
        "action": "PLANNING_LAUNCH",
        "adapterId": adapter_id,
        "sessionId": session_id,
        "requestedMode": requested_mode,
        "input": _planning_input(input_summary),
        "process": {
            "status": "NOT_STARTED",
            "exitCode": None,
            "timedOut": False,
            "inputBytes": 0,
            "outputBytes": 0,
            "outputLimitExceeded": False,
            "redactionApplied": False,
            "rawOutputStored": False,
        },
        "result": None,
        "usageEvidence": {
            "confidence": "MISSING",
            "inputTokens": None,
            "outputTokens": None,
            "moneyFieldsCanonical": False,
        },
        "processCalls": 0,
        "implementationAuthorized": False,
        "requiresReview": True,
        "rawTaskTextStored": False,
        "hostLaunchStarted": False,
        "modelCallsStarted": False,
        "secretsWritten": False,
        "nativeConfigWritten": False,
        "blockers": [blocker],
        "productionPromotionClaimed": False,
    }
    return {**body, "receiptDigest": canonical_digest(body)}


def _task_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    planning_value = receipt.get("planningImport")
    planning: dict[str, Any] = planning_value if isinstance(planning_value, dict) else {}
    session_value = receipt.get("adapterSessionReceipt")
    session: dict[str, Any] = session_value if isinstance(session_value, dict) else {}
    next_action_value = session.get("nextAction")
    next_action: dict[str, Any] = next_action_value if isinstance(next_action_value, dict) else {}
    recommendation_value = receipt.get("reviewMeshRecommendation")
    recommendation: dict[str, Any] = recommendation_value if isinstance(recommendation_value, dict) else {}
    return {
        "schemaVersion": receipt.get("schemaVersion"),
        "status": receipt.get("status"),
        "action": receipt.get("action"),
        "detectedTaskShape": receipt.get("detectedTaskShape"),
        "recommendedQualityProfiles": list(receipt.get("recommendedQualityProfiles", [])),
        "planningImportDigest": planning.get("importDigest"),
        "sessionReceiptDigest": session.get("receiptDigest"),
        "riskAdvisory": receipt.get("riskAdvisory") if isinstance(receipt.get("riskAdvisory"), dict) else None,
        "riskExecutionProfile": next_action.get("riskExecutionProfile")
        if isinstance(next_action.get("riskExecutionProfile"), dict)
        else None,
        "riskProfileRequiredAtTaskStart": bool(next_action.get("riskProfileRequiredAtTaskStart")),
        "reviewRecommendation": {
            "recommendedMode": recommendation.get("recommendedMode"),
            "phaseCoverage": list(recommendation.get("phaseCoverage", [])),
            "requiredReviewers": recommendation.get("requiredReviewers"),
            "advisoryOnly": recommendation.get("advisoryOnly"),
            "recommendationDigest": recommendation.get("recommendationDigest"),
        }
        if recommendation
        else None,
        "receiptDigest": receipt.get("receiptDigest"),
    }


def _resume_summary(receipt: dict[str, Any], *, session: dict[str, Any] | None = None) -> dict[str, Any]:
    summary = {
        "schemaVersion": receipt.get("schemaVersion"),
        "status": receipt.get("status"),
        "lineageStatus": receipt.get("lineageStatus"),
        "managedWorkflow": bool(receipt.get("managedWorkflow")),
        "lifecycleCoverageClaimed": bool(receipt.get("lifecycleCoverageClaimed")),
        "receiptDigest": receipt.get("receiptDigest"),
    }
    if session and isinstance(session.get("contextCheckpointPolicy"), dict):
        summary["contextCheckpointPolicy"] = session["contextCheckpointPolicy"]
    return summary


def _claims_execution(receipt: dict[str, Any]) -> bool:
    return any(
        bool(receipt.get(field)) for field in ("executionStarted", "hostLaunchStarted", "lifecycleCoverageClaimed")
    )


def _safe_input(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return _empty_input()
    return {
        "type": value.get("type", "NONE"),
        "label": value.get("label"),
        "digest": value.get("digest", sha256_hex(b"")),
        "byteCount": value.get("byteCount", 0),
        "rawTextStored": False,
    }


def _source_input(kind: str, label: str, data: bytes) -> dict[str, Any]:
    return {"type": kind, "label": label, "digest": sha256_hex(data), "byteCount": len(data), "rawTextStored": False}


def _planning_input(input_summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": str(input_summary.get("type", "NONE")),
        "sha256": str(input_summary.get("digest", sha256_hex(b""))),
        "byteCount": int(input_summary.get("byteCount", 0)),
        "rawTaskTextStored": False,
    }


def _planning_preparation(adapter_id: str) -> dict[str, str]:
    profile = f".alk/host-launch/{adapter_id}.json"
    return {
        "profileCommand": f"agent-lifecycle adapter launch-profile --adapter {adapter_id} --out {profile}",
        "preflightCommand": f"agent-lifecycle host-launch preflight --profile {profile}",
    }


def _portable_planning_receipt(receipt: dict[str, Any], *, task_text: str) -> dict[str, Any]:
    """Remove exact input echoes before a host receipt crosses the public facade."""

    body = {
        str(key): _redact_task_echo(value, task_text=task_text)
        for key, value in receipt.items()
        if key != "receiptDigest"
    }
    return {**body, "receiptDigest": canonical_digest(body)}


def _redact_task_echo(value: Any, *, task_text: str) -> Any:
    if isinstance(value, str):
        return value.replace(task_text, "[REDACTED_TASK_INPUT]") if task_text else value
    if isinstance(value, list):
        return [_redact_task_echo(item, task_text=task_text) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_task_echo(item, task_text=task_text) for key, item in value.items()}
    return value


def _session_input(session_id: str) -> dict[str, Any]:
    encoded = session_id.encode("utf-8")
    return {
        "type": "SESSION",
        "label": session_id,
        "digest": sha256_hex(encoded),
        "byteCount": len(encoded),
        "rawTextStored": False,
    }


def _empty_input() -> dict[str, Any]:
    return {"type": "NONE", "label": None, "digest": sha256_hex(b""), "byteCount": 0, "rawTextStored": False}


def _limit_details(item: dict[str, Any]) -> dict[str, Any]:
    """Project only known measurements. A bounded read cannot give the full file size."""
    code = item.get("code")
    cap = item.get("cap")
    if type(cap) is not int or not 0 < cap <= maxsize:
        return {}
    if code == "start-task-input-too-large":
        field, size = "minimumInputBytes", cap + 1
    elif code == "planning-import-input-cap-exceeded":
        observed = item.get("inputBytes")
        if type(observed) is not int or not cap < observed <= maxsize:
            return {}
        field, size = "inputBytes", observed
    else:
        return {}
    return {
        "cap": cap,
        field: size,
        "message": (
            f"Input is at least {size} bytes (limit {cap} bytes). "
            "Shorten the input or use a short reference to the source."
        ),
    }


def _blocker_summaries(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    summaries: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            summary: dict[str, Any] = {"code": str(item.get("code", "start-delegate-blocked"))}
            if isinstance(item.get("field"), str):
                summary["field"] = item["field"]
            if isinstance(item.get("fields"), list):
                summary["fields"] = [str(field) for field in item["fields"]]
            if isinstance(item.get("message"), str):
                summary["message"] = item["message"]
            for field in ("profileCommand", "preflightCommand", "preparationCommand"):
                if isinstance(item.get(field), str):
                    summary[field] = item[field]
            context = item.get("context")
            if isinstance(context, dict):
                for field in ("profileCommand", "preflightCommand", "preparationCommand"):
                    if isinstance(context.get(field), str):
                        summary[field] = context[field]
            summary.update(_limit_details(item))
            summaries.append(summary)
    return summaries


def _blocked(
    *, adapter_id: str, mode: str, input_summary: dict[str, Any], code: str, limit: int | None = None
) -> dict[str, Any]:
    return build_lifecycle_start_receipt(
        status="BLOCKED",
        adapter_id=adapter_id,
        requested_mode=mode,
        action="BLOCKED",
        input_summary=input_summary,
        blockers=[{"code": code, **_limit_details({"code": code, "cap": limit})}],
    )
