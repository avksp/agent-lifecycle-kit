"""Verify workflow journal evidence for interrupted review recovery."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from io import BufferedReader, RawIOBase
from pathlib import Path
from typing import Any, BinaryIO, cast

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.authority_io import (
    AuthorityAppendInput,
    open_authority_read,
)
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, load_json_object
from agent_lifecycle.contracts.workflow_storage_schemas import MAX_OPERATIONS


@contextmanager
def hold_review_journal(
    root: Path,
    journal_path: Path,
    state: dict[str, Any],
    *,
    observe_line: Callable[[bytes], None] | None = None,
) -> Iterator[tuple[dict[str, dict[str, Any]], AuthorityAppendInput]]:
    with ExitStack() as stack:
        try:
            journal = stack.enter_context(open_authority_read(journal_path, root=root))
        except FileNotFoundError:
            raise LifecycleError("task-snapshot-journal-mismatch", "Workflow requires its native journal") from None
        events = _require_complete_journal(*_journal_records(journal, state, observe_line), state)
        expected = AuthorityAppendInput(os.fstat(journal.fileno()))
        try:
            yield events, expected
        except BaseException as reader_error:
            try:
                stack.close()
            except BaseException as guard_error:
                raise reader_error from guard_error
            raise


def _journal_records(
    handle: BinaryIO, state: dict[str, Any], observe_line: Callable[[bytes], None] | None = None
) -> tuple[dict[str, dict[str, Any]], int]:
    ledger = state["operationLedger"]
    events: dict[str, dict[str, Any]] = {}
    revision = total = count = 0
    reader = BufferedReader(cast(RawIOBase, handle))
    while line := reader.readline(MAX_JSON_INPUT_BYTES + 1):
        count += 1
        total += len(line)
        if total > 64 * 1024 * 1024 or len(line) > MAX_JSON_INPUT_BYTES or count > MAX_OPERATIONS + 1:
            raise LifecycleError("task-snapshot-runtime-limit", "Workflow journal exceeds the snapshot limit")
        if not line.endswith(b"\n"):
            raise LifecycleError("invalid-workflow-event-log", "Cannot append after an unterminated event")
        event = load_json_object(line, label="workflow journal event")
        operation_id = event.get("operationId")
        operation = ledger.get(operation_id) if isinstance(operation_id, str) else None
        operation_id = _require_journal_operation(event, operation_id, operation, state, revision)
        revision = event["stateRevision"]
        if observe_line is not None:
            observe_line(line)
        events[operation_id] = event
    reader.detach()
    return events, revision


def _require_complete_journal(
    events: dict[str, dict[str, Any]], revision: int, state: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    if events.keys() != state["operationLedger"].keys() or not events or revision != state["stateRevision"]:
        raise LifecycleError("task-snapshot-journal-mismatch", "Journal does not match the loaded workflow")
    return events


def _require_journal_operation(
    event: dict[str, Any],
    operation_id: Any,
    operation: dict[str, Any] | None,
    state: dict[str, Any],
    revision: int,
) -> str:
    if (
        not isinstance(operation_id, str)
        or not isinstance(operation, dict)
        or type(operation.get("stateRevision")) is not int
        or type(event.get("stateRevision")) is not int
        or not isinstance(operation.get("eventType"), str)
        or not isinstance(operation.get("recordedAt"), str)
        or event.get("schemaVersion") != "agent-workflow-event.v1"
        or event.get("runId") != state["runId"]
        or event.get("packageId") != state["packageId"]
        or not isinstance(event.get("payload"), dict)
        or any(event.get(key) != operation[key] for key in ("stateRevision", "eventType", "recordedAt"))
        or event["stateRevision"] <= revision
    ):
        raise LifecycleError("task-snapshot-journal-mismatch", "Journal operation differs from loaded workflow")
    return operation_id
