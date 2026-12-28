"""Trusted host retrieval and explicit import. Resolution remains separate."""

from contextlib import suppress
from pathlib import Path
from typing import Any, NamedTuple

from agent_lifecycle.adapter_sessions.external_jobs import load_external_job_response
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.authority_io import create_authority_bytes
from agent_lifecycle.contracts.canonical import load_json_object, prepare_json_object, sha256_hex
from agent_lifecycle.workflow.artifacts import artifact_identity, artifact_path, package_root, require_artifact_identity
from agent_lifecycle.workflow.reviews import (
    open_finding_ids,
    require_review_acceptance,
    validate_task_outcome_review,
)
from agent_lifecycle.workflow.run_transitions import REVIEW_INTERRUPTION_CODES, require_resolvable_blocker
from agent_lifecycle.workflow.selectors import find_task
from agent_lifecycle.workflow.state import load_state, require_current_authorization, require_expected_revision
from agent_lifecycle.workflow.transactions import workflow_transaction


class _SavedReview(NamedTuple):
    state: dict[str, Any]
    raw: bytes
    root: Path
    task: dict[str, Any]
    review: dict[str, Any]


def task_review_descriptor(state: dict[str, Any], task_id: str) -> str:
    """Pin the native task attempt when building the host's external request."""
    task = find_task(state, task_id)
    return canonical_digest(
        {
            "run": state["runId"],
            "task": task_id,
            "attempt": task["attempt"],
            "packet": task["packet"],
            "result": task["result"],
            "plan": state["planDigest"],
        }
    )


@workflow_transaction
def recover_task_review(
    state_path: Path,
    *,
    expected_revision: int,
    request: dict[str, Any],
    preparation: JournalPreparationAdmission,
    job_root: Path,
) -> bytes:
    """Return the original review bytes to the host, without applying the verdict."""
    return _read_review(state_path, expected_revision, request, preparation, job_root).raw


@workflow_transaction
def import_recovered_task_review(
    state_path: Path,
    *,
    expected_revision: int,
    request: dict[str, Any],
    preparation: JournalPreparationAdmission,
    job_root: Path,
    expected_sha256: str,
) -> dict[str, Any]:
    """Install the exact inspected native review once, without resolving the blocker."""
    state, raw, root, task, review = _read_review(state_path, expected_revision, request, preparation, job_root)
    if sha256_hex(raw) != expected_sha256:
        raise LifecycleError("review-import-mismatch", "Saved response differs from the inspected bytes")
    if prepare_json_object(review) != raw:
        raise LifecycleError("non-canonical-artifact", "Import requires the original canonical task review")
    if review["verdict"] == "ACCEPTED":
        require_review_acceptance(task, review)
    elif review["verdict"] == "REWORK":
        open_finding_ids(review)
    relative = artifact_path(task, "review", task["attempt"])
    require_current_authorization(state)
    # Reconcile an interrupted import only if the existing bytes match.
    with suppress(FileExistsError):
        create_authority_bytes(root / relative, raw, root=root)
    return artifact_identity(root, relative, review)


def _read_review(
    state_path: Path,
    expected_revision: int,
    request: dict[str, Any],
    preparation: JournalPreparationAdmission,
    job_root: Path,
) -> _SavedReview:
    state = load_state(state_path)
    require_expected_revision(state, expected_revision)
    blocker = state.get("blocker")
    if not isinstance(blocker, dict) or blocker.get("code") not in REVIEW_INTERRUPTION_CODES:
        raise LifecycleError("review-recovery-ineligible", "An interrupted task review is required")
    require_resolvable_blocker(state_path, state)
    task_id = blocker["reviewSubject"]["taskId"]
    op = preparation.operation
    if (
        op.role != "task_review"
        or op.task_id != task_id
        or op.run_id != state["runId"]
        or op.input_digest != request.get("requestDigest")
        or op.retry_ordinal + 1 != request.get("attempt")
        or request.get("descriptorDigest") != task_review_descriptor(state, task_id)
        or request.get("planDigest") != state["planDigest"]
        or request.get("sourceRevision") != state["sourceRevision"]
    ):
        raise LifecycleError("review-recovery-binding-mismatch", "Request differs from the interrupted review")
    preparation.require_recorded_dispatch()
    payload = load_external_job_response(request, job_root=job_root)["stdout"].encode("utf-8")
    task = find_task(state, task_id)
    root = package_root(state_path, state)
    result = require_artifact_identity(root, task["result"], label="review result")
    review = load_json_object(payload, label="saved review")
    validate_task_outcome_review(state, task, review, result=result)
    return _SavedReview(state, payload, root, task, review)
