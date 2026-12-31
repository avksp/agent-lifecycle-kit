"""Pure prerequisite declarations and stable local acceptance checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError, canonical_digest, sha256_hex
from agent_lifecycle.contracts.canonical import MAX_JSON_INPUT_BYTES, load_json_object
from agent_lifecycle.contracts.paths import read_stable_repository_file
from agent_lifecycle.contracts.prerequisites import prerequisite_dependencies
from agent_lifecycle.review.validation import validate_independent_review


def validate_prerequisite_acceptance(
    manifest: dict[str, Any],
    *,
    repository_root: Path,
) -> dict[str, Any]:
    """Check declared evidence bytes and independent ACCEPTED identity locally.

    This validates declared independent review, not host attestation, publication
    or release promotion. Callers must invoke it before their first mutation.
    """
    dependencies = prerequisite_dependencies(manifest)
    for entry in dependencies:
        raw = read_stable_repository_file(
            repository_root,
            entry["evidencePath"],
            max_bytes=MAX_JSON_INPUT_BYTES,
            label="prerequisite acceptance",
        )
        if sha256_hex(raw) != entry["sha256"]:
            _fail("hash-mismatch", "prerequisite acceptance byte hash differs")
        receipt = load_json_object(raw, label="prerequisite acceptance")
        if any(receipt.get(key) != entry[key] for key in ("packageId", "sourceRevision")):
            _fail("identity-mismatch", "prerequisite package or source revision differs")
        validation = validate_independent_review(receipt)
        if validation["verdict"] != "ACCEPTED":
            _fail("not-accepted", "prerequisite needs implementation acceptance")
    body = {
        "schemaVersion": "agent-prerequisite-acceptance-validation.v1",
        "status": "PASS",
        "dependencies": dependencies,
        "guarantee": "DECLARED",
        "productionPromotionClaimed": False,
    }
    return {**body, "validationDigest": canonical_digest(body)}


def _fail(reason: str, message: str) -> None:
    raise LifecycleError(f"prerequisite-acceptance-{reason}", message)
