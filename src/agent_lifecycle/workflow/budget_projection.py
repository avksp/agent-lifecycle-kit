"""Verify the two native workflow files of a read-only budget projection."""

from __future__ import annotations

import hashlib
from pathlib import Path

from agent_lifecycle.contracts import LifecycleError, canonical_bytes, canonical_digest
from agent_lifecycle.contracts.authority_io import open_authority_read
from agent_lifecycle.workflow.artifacts import require_artifact_identity
from agent_lifecycle.workflow.events import event_log_path

_INVALID = "active-budget-amendment-invalid"


def _file(root: Path, path: Path, records) -> dict:
    digest = hashlib.sha256()
    size = 0
    with open_authority_read(path, root=root) as stream:
        for record in records:
            expected = canonical_bytes(record) + b"\n"
            if stream.read(len(expected)) != expected:
                raise LifecycleError(_INVALID, "Projected workflow bytes differ from the inspected records")
            digest.update(expected)
            size += len(expected)
        if stream.read(1):
            raise LifecycleError(_INVALID, "Unexpected data after the projected workflow records")
    return dict(path=path.relative_to(root).as_posix(), bytes=size, sha256=digest.hexdigest())


def require_budget_projection(root: Path, path: Path, state: dict, events: dict, projection: dict) -> None:
    """Bind the exact native state and ordered event bundle to the current acknowledged generation."""
    ack = require_artifact_identity(root, projection["ackRef"], label="budget projection ACK")
    records = list(events.values())
    expected = {
        **projection,
        "schemaVersion": "agent-budget-projection-ack.v1",
        "files": [_file(root, path, (state,)), _file(root, event_log_path(path, state), records)],
    }
    del expected["ackRef"]
    if projection["eventBundleDigest"] != canonical_digest(records) or canonical_digest(ack) != canonical_digest(
        expected
    ):
        raise LifecycleError(_INVALID, "Budget projection ACK does not match the current workflow files")
