"""Execution authorization transitions."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from agent_lifecycle.contracts import LifecycleError, canonical_digest, read_json_object
from agent_lifecycle.contracts.canonical import load_json_object
from agent_lifecycle.contracts.operator_signature import (
    MAX_SIGNATURE_BYTES,
    expected_operator_decision,
    operator_observed_at,
    verify_operator_envelope,
    verify_operator_subject,
)
from agent_lifecycle.contracts.operator_signature_schemas import (
    operator_interval,
    require_operator_authority,
    validate_operator_envelope,
)
from agent_lifecycle.contracts.paths import normalize_repo_path, read_stable_repository_file
from agent_lifecycle.contracts.workflow_authorization_schemas import (
    WORKFLOW_AUTHORIZATION_RECEIPT,
    WORKFLOW_AUTHORIZATION_RENEWAL_RECEIPT,
    WORKFLOW_RETAINED_RESULT_AUTHORIZATION,
    authorization_renewal_bindings,
    require_consumed_execution_grant,
    require_open_retained_result_deadlines,
    require_retained_result_authorization_window,
    validate_retained_result_authorization,
    validate_workflow_authorization_receipt,
    validate_workflow_authorization_renewal_receipt,
)
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V7
from agent_lifecycle.workflow.artifacts import artifact_identity, package_root, require_artifact_identity
from agent_lifecycle.workflow.events import event_log_path, read_events
from agent_lifecycle.workflow.operation_kernel import commit_state, load_for_update
from agent_lifecycle.workflow.query import status
from agent_lifecycle.workflow.state import load_state, now_iso
from agent_lifecycle.workflow.transactions import workflow_transaction

_RETAINED_RESULT_ERROR = "invalid-retained-result-authorization"


@workflow_transaction
def authorize_execution(
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int,
    source_revision: str,
    receipt_path: str,
    reason: str,
) -> dict[str, Any]:
    """Consume one unexpired authorization receipt and move a run to READY."""

    state = load_for_update(
        state_path, operation_id=operation_id, expected_revision=expected_revision, authorization_required=False
    )
    if state.get("phase") != "AWAITING_AUTHORIZATION":
        raise LifecycleError("invalid-phase", "execution authorization requires AWAITING_AUTHORIZATION phase")
    if state.get("startMode") == "plan-only":
        raise LifecycleError("plan-only-not-executable", "plan-only workflow cannot receive execution authorization")
    if state.get("sourceRevision") != source_revision:
        raise LifecycleError("source-revision-mismatch", "source revision mismatch")
    authorization = state.get("authorization")
    if not isinstance(authorization, dict) or authorization.get("required") is not True:
        raise LifecycleError("authorization-not-required", "workflow does not require execution authorization")
    root = package_root(state_path, state)
    receipt_rel = normalize_repo_path(receipt_path, label="authorization receipt")
    receipt = read_json_object(root / receipt_rel, label="authorization receipt")
    validation = validate_workflow_authorization_receipt(receipt, state=state)
    used_ids, _ = _authorization_history(state_path, state)
    if validation["authorizationId"] in used_ids:
        raise LifecycleError("authorization-receipt-replayed", "Authorization identity was already consumed")
    operator_signature = verify_operator_subject(
        state,
        "authorize",
        root=root,
        signature_path=receipt_rel + ".operator-signature.json",
        observed_at=operator_observed_at(),
        operation_id=operation_id,
        subject=receipt,
    )
    identity = artifact_identity(root, receipt_rel, receipt)
    state["authorization"] = {
        "required": False,
        "granted": True,
        "grantedBy": validation["authorizedBy"],
        "grantedAt": now_iso(),
        "expiresAt": validation["expiresAt"],
        "authorizationReceipt": identity,
    }
    state["phase"] = "READY"
    if operator_signature is not None:
        state["authorization"]["operatorSignature"] = operator_signature
    state["lastReason"] = reason
    commit_state(
        state_path,
        state,
        operation_id=operation_id,
        event_type="execution-authorized",
        payload={
            "authorizationId": validation["authorizationId"],
            "authorizationReceipt": identity,
            **({"operatorSignature": operator_signature} if operator_signature is not None else {}),
            "reason": reason,
        },
    )
    return status(state_path)


@workflow_transaction
def renew_execution_authorization(
    state_path: Path,
    *,
    operation_id: str,
    expected_revision: int,
    source_revision: str,
    receipt_path: str,
    reason: str,
) -> dict[str, Any]:
    """Consume a fresh same-run grant; preserve the existing phase and subjects."""
    state = load_for_update(
        state_path, operation_id=operation_id, expected_revision=expected_revision, authorization_required=False
    )
    if state.get("sourceRevision") != source_revision:
        raise LifecycleError("source-revision-mismatch", "source revision mismatch")
    root = package_root(state_path, state)
    authorization = require_consumed_execution_grant(state)
    previous_identity, previous = _read_consumed_receipt(root, authorization, "invalid-authorization-renewal")
    receipt_rel = normalize_repo_path(receipt_path, label="authorization renewal receipt")
    if receipt_rel == previous_identity["path"]:
        raise LifecycleError("authorization-receipt-replayed", "Renewal must use a new immutable receipt")
    receipt = read_json_object(root / receipt_rel, label="authorization renewal receipt")
    used_ids, _ = _authorization_history(state_path, state)
    validation = validate_workflow_authorization_renewal_receipt(
        receipt, state=state, previous_receipt=previous, used_authorization_ids=used_ids
    )
    operator_signature = verify_operator_subject(
        state,
        "authorize",
        root=root,
        signature_path=receipt_rel + ".operator-signature.json",
        observed_at=operator_observed_at(),
        operation_id=operation_id,
        subject=receipt,
    )
    identity = artifact_identity(root, receipt_rel, receipt)
    bindings = authorization_renewal_bindings(state)
    state["authorization"] = {
        **authorization,
        "grantedBy": validation["authorizedBy"],
        "grantedAt": now_iso(),
        "expiresAt": validation["expiresAt"],
        "authorizationReceipt": identity,
    }
    if operator_signature is not None:
        state["authorization"]["operatorSignature"] = operator_signature
    state["lastReason"] = reason
    commit_state(
        state_path,
        state,
        operation_id=operation_id,
        event_type="execution-authorization-renewed",
        payload={
            **bindings,
            "previousAuthorization": authorization,
            **({"operatorSignature": operator_signature} if operator_signature is not None else {}),
            "previousAuthorizationId": previous["authorizationId"],
            "authorizationId": receipt["authorizationId"],
            "authorizationReceipt": identity,
            "expiresAt": validation["expiresAt"],
            "reason": reason,
        },
    )
    return status(state_path)


def _read_consumed_receipt(
    root: Path, grant: dict[str, Any], failure_code: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    identity = grant["authorizationReceipt"]
    if not isinstance(identity, dict) or not isinstance(identity.get("path"), str):
        raise LifecycleError(failure_code, "The consumed grant must have an immutable receipt")
    return identity, require_artifact_identity(root, identity, label="previous authorization receipt")


def _authorization_history(state_path: Path, state: dict[str, Any]) -> tuple[set[str], dict[str, Any] | None]:
    root = package_root(state_path, state)
    used_ids, latest, _ = _validate_authorization_history(root, state, read_events(event_log_path(state_path, state)))
    return used_ids, latest


def _validate_authorization_history(
    root: Path,
    state: dict[str, Any],
    events: Iterable[dict[str, Any]],
    *,
    execution_records: list[tuple[dict, dict]] | None = None,
    strict_native: bool = False,
) -> tuple[set[str], dict[str, Any] | None, dict[str, Any] | None]:
    used_ids: set[str] = set()
    latest = None
    latest_receipt = None
    execution_id = None
    for event in events:
        if event.get("runId") != state["runId"] or event.get("packageId") != state["packageId"]:
            continue
        event_type = event.get("eventType")
        payload = event.get("payload")
        if event_type in ("task-result-committed", "execution-authorized", "execution-authorization-renewed"):
            if not isinstance(payload, dict):
                raise LifecycleError(
                    "invalid-workflow-event-log", "Authorization or task result event payload is invalid"
                )
        else:
            continue
        if event_type == "task-result-committed":
            if "retainedResultRegistration" not in payload:
                continue
            registration = payload["retainedResultRegistration"]
            if not isinstance(registration, dict):
                raise LifecycleError("invalid-workflow-event-log", "Retained result registration event is invalid")
            receipt = _historical_receipt(
                root, registration.get("authorizationReceipt"), WORKFLOW_RETAINED_RESULT_AUTHORIZATION
            )
            receipt_id = receipt["authorizationId"]
            if registration.get("authorizationId") != receipt_id:
                raise LifecycleError("invalid-workflow-event-log", "Recorded registration authorization ID differs")
            if strict_native and receipt_id in used_ids:
                raise LifecycleError("invalid-workflow-event-log", "Repeated authorization ID")
            used_ids.add(receipt_id)
        else:
            initial = event_type == "execution-authorized"
            schema = WORKFLOW_AUTHORIZATION_RECEIPT if initial else WORKFLOW_AUTHORIZATION_RENEWAL_RECEIPT
            receipt = _historical_receipt(root, payload.get("authorizationReceipt"), schema)
            actual = receipt["authorizationId"]
            if payload.get("authorizationId", actual if initial and not strict_native else None) != actual:
                raise LifecycleError("invalid-workflow-event-log", "Recorded execution authorization ID differs")
            if not initial:
                _require_renewal_predecessor(payload, receipt, latest, execution_id, strict_native=strict_native)
            if execution_records is not None:
                execution_records.append((event, receipt))
            latest, latest_receipt, execution_id = event, receipt, actual
            if strict_native and actual in used_ids:
                raise LifecycleError("invalid-workflow-event-log", "Repeated authorization ID")
            used_ids.add(actual)
    return used_ids, latest, latest_receipt


def _require_renewal_predecessor(
    payload: dict[str, Any],
    receipt: dict[str, Any],
    latest: dict[str, Any] | None,
    execution_id: str | None,
    *,
    strict_native: bool,
) -> None:
    predecessor = receipt.get("previousAuthorizationReceipt")
    recorded = payload.get("previousAuthorization")
    if (
        latest is None
        or payload.get("previousAuthorizationId") != execution_id
        or predecessor != latest["payload"]["authorizationReceipt"]
        or not isinstance(recorded, dict)
        or predecessor != recorded.get("authorizationReceipt")
        or (strict_native and predecessor != payload.get("previousAuthorizationReceipt"))
    ):
        raise LifecycleError("invalid-workflow-event-log", "Renewal predecessor differs")


def _historical_receipt(root: Path, identity: Any, schema: str) -> dict[str, Any]:
    if not isinstance(identity, dict):
        raise LifecycleError("invalid-workflow-event-log", "Authorization history lacks an immutable receipt")
    receipt = require_artifact_identity(root, identity, label="consumed authorization")
    value = receipt.get("authorizationId")
    if receipt.get("schemaVersion") != schema or not isinstance(value, str) or not value:
        raise LifecycleError("invalid-workflow-event-log", "Historical authorization ID is unavailable")
    return receipt


def _require_current_predecessor(
    state: dict[str, Any],
    previous: dict[str, Any],
    latest: dict[str, Any] | None,
    *,
    failure_code: str = _RETAINED_RESULT_ERROR,
) -> dict[str, Any]:
    grant = state["authorization"]
    if (
        latest is None
        or latest["stateRevision"] != previous["stateRevision"] + 1
        or any(previous[key] != state[key] for key in ("planRevision", "planDigest", "sourceRevision"))
        or latest["payload"].get("authorizationReceipt") != grant["authorizationReceipt"]
        or latest["payload"].get("operatorSignature") != grant.get("operatorSignature")
        or state["operationLedger"].get(latest.get("operationId"))
        != {
            "stateRevision": latest["stateRevision"],
            "eventType": latest["eventType"],
            "recordedAt": latest.get("recordedAt"),
        }
    ):
        raise LifecycleError(failure_code, "The latest execution grant differs from its consuming operation")
    return latest


def _require_predecessor_signature(
    root: Path,
    state: dict[str, Any],
    previous: dict[str, Any],
    latest: dict[str, Any],
    *,
    failure_code: str = _RETAINED_RESULT_ERROR,
) -> None:
    grant = state["authorization"]
    policy = state.get("operatorSignaturePolicy")
    if isinstance(policy, dict) and policy["mode"] == "required":
        path = grant["authorizationReceipt"]["path"] + ".operator-signature.json"
        signed, artifact = _read_operator_envelope(root, path)
        expected = expected_operator_decision(
            {**state, "stateRevision": previous["stateRevision"]},
            "authorize",
            operation_id=latest["operationId"],
            subject=previous,
        )
        # Revalidate the exact historical subject without making a wall-clock claim.
        proof = verify_operator_envelope(policy, signed, expected, observed_at=signed["payload"]["validFrom"])
        if proof["signatureVerified"] is not True or {**proof, "artifact": artifact} != grant.get("operatorSignature"):
            raise LifecycleError(failure_code, "Required predecessor signature evidence is invalid")


def _read_operator_envelope(root: Path, path: str) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = read_stable_repository_file(root, path, max_bytes=MAX_SIGNATURE_BYTES, label="operator signature")
    signed = validate_operator_envelope(load_json_object(raw))
    return signed, {"path": path, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def verify_current_execution_grant(
    root: Path,
    state: dict[str, Any],
    events: Iterable[dict[str, Any]],
    *,
    failure_code: str,
    execution_records: list[tuple[dict, dict]] | None = None,
) -> dict[str, Any]:
    """Verify historical identity on a complete validated snapshot held by the caller.

    This does not establish freshness or authorize new work.
    """
    if state.get("schemaVersion") != WORKFLOW_STATE_V7 or not require_operator_authority(state, state=True):
        raise LifecycleError(failure_code, "A signed native v7 execution grant is required")
    grant = require_consumed_execution_grant(state, failure_code=failure_code)
    _, latest, receipt = _validate_authorization_history(
        root, state, events, strict_native=True, execution_records=execution_records
    )
    if receipt is None:
        raise LifecycleError(failure_code, "Execution grant has no consuming event")
    latest = _require_current_predecessor(state, receipt, latest, failure_code=failure_code)
    _require_predecessor_signature(root, state, receipt, latest, failure_code=failure_code)
    if receipt.get("expiresAt") != grant.get("expiresAt"):
        raise LifecycleError(failure_code, "Execution deadline differs from the consumed grant")
    return grant["authorizationReceipt"]


class _RegistrationInputs(NamedTuple):
    receipt: dict[str, Any]
    identity: dict[str, Any]
    previous: dict[str, Any]
    used_ids: set[str]
    latest: dict[str, Any]


def read_registration_inputs(state_path: Path, state: dict[str, Any], receipt_path: str) -> _RegistrationInputs:
    """Check authorization history before preparing a retained product snapshot."""
    root = package_root(state_path, state)
    grant = require_consumed_execution_grant(state, failure_code=_RETAINED_RESULT_ERROR)
    previous_identity, previous = _read_consumed_receipt(root, grant, _RETAINED_RESULT_ERROR)
    path = normalize_repo_path(receipt_path, label="retained result authorization")
    if path == previous_identity["path"]:
        raise LifecycleError("authorization-receipt-replayed", "Registration requires a new immutable receipt")
    receipt = read_json_object(root / path, label="retained result authorization")
    identity = artifact_identity(root, path, receipt)
    used_ids, latest = _authorization_history(state_path, state)
    if isinstance(receipt.get("authorizationId"), str) and receipt["authorizationId"] in used_ids:
        raise LifecycleError("authorization-receipt-replayed", "Authorization identity was already consumed")
    latest = _require_current_predecessor(state, previous, latest)
    return _RegistrationInputs(receipt, identity, previous, used_ids, latest)


def verify_retained_result_registration(
    state_path: Path,
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    inputs: _RegistrationInputs,
    bindings: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[], None]]:
    root = package_root(state_path, state)
    receipt, identity, previous, used_ids, latest = inputs
    path = identity["path"]
    signed_bindings = validate_retained_result_authorization(
        receipt, state=state, previous_receipt=previous, bindings=bindings, used_authorization_ids=used_ids
    )

    _require_predecessor_signature(root, state, previous, latest)

    def require_windows(observed_at: str) -> None:
        now = datetime.fromisoformat(observed_at)
        require_open_retained_result_deadlines(state, task, now=now)
        require_retained_result_authorization_window(receipt, now=now)

    signature_path = path + ".operator-signature.json"
    observed_at = operator_observed_at()
    require_windows(observed_at)
    signature = verify_operator_subject(
        state,
        "authorize",
        root=root,
        signature_path=signature_path,
        observed_at=observed_at,
        operation_id=bindings["operationId"],
        subject=receipt,
    )
    if signature is None or signature["status"] != "VALID" or signature["signatureVerified"] is not True:
        raise LifecycleError("operator-signature-required", "Registration requires a verified operator signature")
    if receipt["authorizedBy"] != signature["signerFingerprint"]:
        raise LifecycleError("operator-signature-invalid", "Registration actor differs from the verified signer")
    signed_artifact = signature["artifact"]

    def recheck() -> None:
        require_artifact_identity(root, identity, label="retained result authorization")
        if _authorization_history(state_path, state) != (used_ids, latest):
            raise LifecycleError(_RETAINED_RESULT_ERROR, "Authorization history changed before registration")
        _require_current_predecessor(state, previous, latest)
        _require_predecessor_signature(root, state, previous, latest)
        signed, artifact = _read_operator_envelope(root, signature_path)
        if artifact != signed_artifact:
            raise LifecycleError("retained-result-evidence-changed", "Registration signature changed")
        # The verified interval lies within the pinned key interval.
        start, end = operator_interval(signed["payload"])
        if canonical_digest(load_state(state_path)) != signed_bindings["registrationStateDigest"]:
            raise LifecycleError("state-revision-mismatch", "Workflow state changed before registration commit")
        final_observation = operator_observed_at()
        require_windows(final_observation)
        if not start <= datetime.fromisoformat(final_observation) < end:
            raise LifecycleError("operator-signature-invalid", "Registration signature expired or is not yet valid")

    return {
        "authorizationId": receipt["authorizationId"],
        "authorizationReceipt": identity,
        "operatorSignature": signature,
        "bindings": signed_bindings,
    }, recheck


__all__ = ["authorize_execution", "renew_execution_authorization"]
