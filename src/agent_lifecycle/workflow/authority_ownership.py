"""Bind observed workflow records to the selected state and its operation journal."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.authority_io import authority_location, read_authority_bytes
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, load_json_object
from agent_lifecycle.contracts.paths import normalize_repo_path
from agent_lifecycle.contracts.workflow_state_authority import historical_snapshots, validate_workflow_authority
from agent_lifecycle.contracts.workflow_state_schemas import WORKFLOW_STATE_V4, WORKFLOW_STATE_V5, WORKFLOW_STATE_V7
from agent_lifecycle.contracts.workflow_storage_schemas import uses_reference_storage
from agent_lifecycle.workflow._review_journal import hold_review_journal
from agent_lifecycle.workflow.events import event_log_path


def storage_migration_receipt(source: dict[str, Any], raw: bytes, state_name: str, operation_id: str) -> dict[str, Any]:
    raw_sha = hashlib.sha256(raw).hexdigest()
    body = {
        "schemaVersion": "agent-workflow-storage-migration-receipt.v1",
        "status": "PASS",
        "runId": source["runId"],
        "packageId": source["packageId"],
        "fromSchemaVersion": WORKFLOW_STATE_V4,
        "toSchemaVersion": WORKFLOW_STATE_V5,
        "sourceStateSha256": raw_sha,
        "sourceStateBytes": len(raw),
        "sourceStateRevision": source["stateRevision"],
        "targetStateRevision": source["stateRevision"] + 1,
        "operationId": operation_id,
        "storageRoot": state_name + ".storage",
        "backupPath": state_name + ".v4-backup-" + raw_sha + ".json",
    }
    return {**body, "receiptDigest": canonical_digest(body)}


def _verify_backup(
    root: Path, state_name: str, state: dict[str, Any], events: dict[str, dict[str, Any]], receipt: dict[str, Any]
) -> None:
    operation = receipt.get("operationId")
    event = events.get(operation) if isinstance(operation, str) else None
    if not uses_reference_storage(state) or not event or event.get("eventType") != "workflow-state-migrated":
        raise LifecycleError("runtime-binding-mismatch", "Storage migration operation is missing")
    digest = receipt.get("sourceStateSha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise LifecycleError("runtime-binding-mismatch", "Invalid migration source digest")
    path = f"{state_name}.v4-backup-{digest}.json"
    if receipt.get("backupPath") != path:
        raise LifecycleError("runtime-binding-mismatch", "Unexpected storage backup path")
    try:
        raw = read_authority_bytes(root / path, root=root, max_bytes=MAX_JSON_INPUT_BYTES)
    except OSError as exc:
        raise LifecycleError("runtime-binding-mismatch", "Storage backup is unavailable") from exc
    source = load_json_object(raw, label="migration source")
    if source.get("schemaVersion") != WORKFLOW_STATE_V4:
        raise LifecycleError("runtime-binding-mismatch", "Storage migration source must be v4")
    validate_workflow_authority(source)
    expected = storage_migration_receipt(source, raw, state_name, event["operationId"])
    if (
        canonical_bytes(expected) != canonical_bytes(receipt)
        or canonical_bytes(event["payload"].get("migrationReceipt")) != canonical_bytes(receipt)
        or event["stateRevision"] != expected["targetStateRevision"]
        or state["storage"]["root"] != expected["storageRoot"]
        or state["runId"] != source["runId"]
        or state["packageId"] != source["packageId"]
    ):
        raise LifecycleError("runtime-binding-mismatch", "Storage backup differs from its migration")


def signed_grant_paths(state: dict[str, Any]) -> set[str]:
    """Reserve destinations only. Classification requires the verified journal and grant."""
    policy = state.get("operatorSignaturePolicy")
    grant = state.get("authorization")
    if (
        state.get("schemaVersion") != WORKFLOW_STATE_V7
        or not isinstance(policy, dict)
        or policy.get("mode") != "required"
    ):
        return set()
    if not isinstance(grant, dict) or grant.get("granted") is not True:
        return set()
    receipt = grant.get("authorizationReceipt")
    if not isinstance(receipt, dict) or not isinstance(receipt.get("path"), str):
        return set()
    path = normalize_repo_path(receipt["path"])
    return {path, path + ".operator-signature.json"}


def _verify_signed_grant(root: Path, state: dict, events: dict, candidates: set[str]) -> set[str]:
    from agent_lifecycle.workflow.authorization import verify_current_execution_grant

    if any(not key or event["stateRevision"] != n for n, (key, event) in enumerate(events.items(), 2)):
        raise LifecycleError("task-snapshot-journal-mismatch", "Expected continuous signed workflow history")
    records: list[tuple[dict, dict]] = []
    verify_current_execution_grant(
        root, state, events.values(), failure_code="runtime-binding-mismatch", execution_records=records
    )
    if not candidates or len(records) < 2 or not state.get("priorSnapshots"):
        return set()
    return _prior_signed_grants(root, state, records[:-1], candidates)


def _require_consumed_operation(state: dict, event: dict, receipt: dict) -> None:
    ledger = {key: event[key] for key in ("stateRevision", "eventType", "recordedAt")}
    if (
        state["operationLedger"].get(event["operationId"]) != ledger
        or receipt.get("stateRevision") != event["stateRevision"] - 1
        or receipt.get("receiptDigest") != canonical_digest({k: v for k, v in receipt.items() if k != "receiptDigest"})
    ):
        raise LifecycleError("runtime-binding-mismatch", "Consumed authorization differs from its operation")


def _prior_signed_grants(root: Path, state: dict, records: list[tuple[dict, dict]], candidates: set[str]) -> set[str]:
    from agent_lifecycle.workflow.authorization import _require_predecessor_signature

    keys = ("runId", "packageId", "planRevision", "planDigest", "sourceRevision")
    plans = {
        tuple(plan.get(k) for k in keys): {
            k: plan.get(k) for k in (*keys, "operatorSignaturePolicy", "operatorSignatureAuthority")
        }
        for plan in historical_snapshots(state, root=root)
        if plan.get("operatorSignaturePolicy") == state.get("operatorSignaturePolicy")
        and plan["planRevision"] < state["planRevision"]
    }
    verified: set[str] = set()
    for event, receipt in records:
        payload = event["payload"]
        path = payload["authorizationReceipt"]["path"]
        observed = candidates & {path, path + ".operator-signature.json"}
        prior = plans.get(tuple(receipt.get(k) for k in keys))
        if not observed or prior is None:
            continue
        _require_consumed_operation(state, event, receipt)
        subject = dict(prior, schemaVersion=WORKFLOW_STATE_V7, authorization=payload)
        _require_predecessor_signature(root, subject, receipt, event, failure_code="runtime-binding-mismatch")
        verified.update(observed)
    return verified


def _verified_v4_grants(root: Path, state: dict, events: dict, candidates: set[str]) -> set[str]:
    from agent_lifecycle.workflow.authorization import _require_current_predecessor, _validate_authorization_history

    if not any(
        event["payload"]["authorizationReceipt"].get("path") in candidates
        for event in events.values()
        if event.get("eventType") in {"execution-authorized", "execution-authorization-renewed"}
        and isinstance(event.get("payload"), dict)
        and isinstance(event["payload"].get("authorizationReceipt"), dict)
    ):
        return set()
    records: list[tuple[dict, dict]] = []
    _, latest, consumed = _validate_authorization_history(root, state, events.values(), execution_records=records)
    if consumed is None:
        raise LifecycleError("runtime-binding-mismatch", "Missing consumed authorization")
    _require_current_predecessor(state, consumed, latest, failure_code="runtime-binding-mismatch")
    keys = ("runId", "packageId", "planRevision", "planDigest", "sourceRevision")
    plans = {tuple(plan.get(key) for key in keys) for plan in [state, *state.get("priorSnapshots", [])]}
    paths = set()
    for event, receipt in records:
        path = event["payload"]["authorizationReceipt"]["path"]
        if path not in candidates:
            continue
        if tuple(receipt.get(key) for key in keys) not in plans:
            raise LifecycleError("runtime-binding-mismatch", "Consumed authorization differs from its operation")
        _require_consumed_operation(state, event, receipt)
        paths.add(path)
    return paths


def verified_authority_paths(
    root: Path,
    state_path: Path,
    state: dict[str, Any],
    candidates: set[str],
    *,
    verify_commit: Callable[[dict[str, dict[str, Any]]], str] | None = None,
    observe_line: Callable[[bytes], None] | None = None,
    check_grant: bool = False,
) -> set[str]:
    _, name = authority_location(state_path, root=root)
    journal = event_log_path(state_path, state)
    _, journal_name = authority_location(journal, root=root)
    paths = {name, journal_name} & candidates
    grant = signed_grant_paths(state) if check_grant else set()
    receipt = state.get("storageMigration")
    backup = receipt.get("backupPath") if isinstance(receipt, dict) else None
    check_backup = isinstance(backup, str) and backup in candidates
    authorization = state.get("authorization") or {}
    legacy = (
        state.get("schemaVersion") == WORKFLOW_STATE_V4
        and candidates
        and authorization.get("granted")
        and authorization.get("authorizationReceipt")
    )
    if not paths and not grant and not legacy and not check_backup and verify_commit is None:
        return set()
    raw = read_authority_bytes(state_path, root=root, max_bytes=MAX_JSON_INPUT_BYTES)
    if raw != canonical_bytes(state) + b"\n":
        raise LifecycleError("runtime-binding-mismatch", "Selected workflow state changed")
    with hold_review_journal(root, journal, state, observe_line=observe_line) as (events, _):
        if legacy:
            paths.update(_verified_v4_grants(root, state, events, candidates))
        if grant:
            paths.update(_verify_signed_grant(root, state, events, candidates))
            paths.update(grant & candidates)
        if verify_commit is not None:
            paths.update({verify_commit(events)} & candidates)
        if isinstance(receipt, dict) and isinstance(backup, str) and check_backup:
            _verify_backup(root, name, state, events, receipt)
            paths.add(backup)
    return paths


def verified_initial_state(root: Path, state_path: Path, state: dict[str, Any], ignored: set[str]) -> set[str]:
    """Only the canonical first state can precede creation of the first event."""
    _, name = authority_location(state_path, root=root)
    if (
        name not in ignored
        or state["stateRevision"] != 1
        or state["operationLedger"]
        or state.get("priorSnapshots")
        or state.get("storageMigration")
        or any(t.get("attempt") != 0 or t.get("attemptHistory") for t in state["tasks"])
    ):
        return set()
    try:
        event_log_path(state_path, state).lstat()
    except FileNotFoundError:
        raw = read_authority_bytes(state_path, root=root, max_bytes=MAX_JSON_INPUT_BYTES)
        if raw == canonical_bytes(state) + b"\n":
            return {name}
    except OSError as exc:
        raise LifecycleError("task-snapshot-journal-mismatch", "Cannot inspect initial workflow journal") from exc
    return set()
