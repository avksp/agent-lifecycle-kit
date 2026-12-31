"""Bounded structured authoring requests; serialization grants no authority."""

from __future__ import annotations

import re
from typing import Any

from agent_lifecycle.contracts.canonical import prepare_json_object
from agent_lifecycle.contracts.errors import LifecycleError
from agent_lifecycle.contracts.paths import normalize_repo_path
from agent_lifecycle.contracts.schema_builders import open_object_schema

AUTHORING_REQUEST = "agent-artifact-authoring-request.v1"
AUTHORING_KINDS = ("json", "task-result", "evidence")
MAX_AUTHORING_BYTES = 262_144
ARTIFACT_AUTHORING_SCHEMAS = {
    AUTHORING_REQUEST: {
        **open_object_schema(
            AUTHORING_REQUEST,
            required=["schemaVersion", "kind", "value", "redactAdvisory"],
            properties={
                "kind": {"enum": list(AUTHORING_KINDS)},
                "value": {"type": "object"},
                "redactAdvisory": {"type": "boolean"},
            },
        ),
        "additionalProperties": False,
    }
}


def validate_authoring_request(value: Any) -> dict[str, Any]:
    """Check the whole request before any output directory can be created."""
    if (
        type(value) is not dict
        or set(value) != {"schemaVersion", "kind", "value", "redactAdvisory"}
        or value["schemaVersion"] != AUTHORING_REQUEST
        or type(value["kind"]) is not str
        or value["kind"] not in AUTHORING_KINDS
        or type(value["value"]) is not dict
        or type(value["redactAdvisory"]) is not bool
    ):
        raise LifecycleError("artifact-authoring-invalid", "Invalid structured authoring request")
    if len(prepare_json_object(value)) > MAX_AUTHORING_BYTES:
        raise LifecycleError("artifact-authoring-too-large", "Authoring request exceeds its byte limit")
    return value


def _proof_entry(entry: Any) -> bool:
    if not isinstance(entry, dict) or set(entry) not in ({"lemma", "status"}, {"lemma", "status", "logPath", "sha256"}):
        return False
    lemma = entry["lemma"]
    if not isinstance(lemma, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,95}", lemma):
        return False
    if entry["status"] not in ("PASS", "FAIL"):
        return False
    if "logPath" not in entry:
        return True
    path, digest = entry["logPath"], entry["sha256"]
    if not isinstance(path, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    try:
        return path == normalize_repo_path(path)
    except LifecycleError:
        return False


def obligation_coverage(value: dict[str, Any]) -> dict[str, Any] | None:
    """Recognize only the local proof map. No file access or proof verification."""
    terminal = value.get("terminalEvidence")
    if len(value) != 1 or not isinstance(terminal, dict) or set(terminal) != {"coverage"}:
        return None
    coverage = terminal["coverage"]
    if not isinstance(coverage, dict) or not 1 <= len(coverage) <= 128:
        return None
    for key, entry in coverage.items():
        if not re.fullmatch(r"[A-Z]-[A-Z][A-Z0-9]{0,31}", key) or not _proof_entry(entry):
            return None
    return coverage
