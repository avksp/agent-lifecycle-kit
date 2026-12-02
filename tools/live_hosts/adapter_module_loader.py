"""Contained loader for adapter-local usage normalizers.

Also owns the shared live-host identifier gate every ``tools/live_hosts/*_harness.py`` runs before it
touches a host, so the gate order cannot drift between harnesses.
"""

from __future__ import annotations

import importlib.util
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from agent_lifecycle.contracts import LifecycleError, sha256_hex
from agent_lifecycle.host_protocol import NormalizedUsage, validate_usage_normalization_profile
from agent_lifecycle.host_protocol.contracts import require_host_identifier

ROOT = Path(__file__).resolve().parents[2]
_ADAPTER_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

# Builds the operation id of the 1-based ``index``-th live invocation from its required operation name.
InvocationIdFor = Callable[[int, str], str]


def live_invocation_id(host: str, index: int, operation_name: str) -> str:
    """The operation id one live conformance invocation derives from its baseline name and position."""

    return f"{host}-{operation_name}-live-{index:02d}"


def live_identifier_blockers(
    *,
    host: str,
    operations: Sequence[str],
    invocation_id_for: InvocationIdFor | None = None,
) -> list[dict[str, Any]]:
    """Blockers for every required operation name and for every id the live loop derives from it.

    ``requiredOperations`` names come from the adapter baseline. Each one is checked as a capability and
    the invocation id built from it (``<host>-<name>-live-NN``) is checked as an operationId: a 64-character
    name is conforming on its own while its derived id is not, and the loop used to learn that from
    ``build_live_operation_record`` only after the host had been invoked and the diagnostic JSON written.
    The live loop must call the same ``invocation_id_for``, so the ids checked here are the ids used.
    """

    derive = invocation_id_for or (lambda index, operation_name: live_invocation_id(host, index, operation_name))
    blockers: list[dict[str, Any]] = []
    for index, operation_name in enumerate(operations, start=1):
        try:
            require_host_identifier(operation_name, "requiredOperations")
        except LifecycleError as error:
            blockers.append({"code": error.code, "message": f"requiredOperations[{index}]: {error.message}"})
            continue
        try:
            require_host_identifier(derive(index, operation_name), "operationId")
        except LifecycleError as error:
            blockers.append(
                {"code": error.code, "message": f"requiredOperations[{index}]: derived invocation id: {error.message}"}
            )
    return blockers


def live_identifier_gate(
    *,
    host: str,
    operations: Sequence[str],
    blockers: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    worktree: Path | None,
    clean_worktree_checker: Callable[[Path], dict[str, Any]],
    invocation_id_for: InvocationIdFor | None = None,
) -> bool:
    """Run the first gates of a live run in the only safe order; tell whether every identifier conforms.

    The order is part of the contract and lives here so that no harness can drift from it:

    1. the clean-worktree check (``git status`` only: no host interaction, nothing written);
    2. the identifier gate over every ``requiredOperations`` name and every id derived from it.

    Returns ``False`` as soon as one identifier is rejected. The caller must then fail closed on the spot
    with ``blockers``: no auth probe, no runner call and no write may follow, because the rejected name would
    otherwise reach the host CLI, a diagnostic path or an envelope that is only checked after the fact.
    A missing or dirty worktree is only recorded in ``blockers``/``checks``, so the caller still collects
    its remaining input blockers exactly as before.
    """

    require_clean_worktree(blockers, checks, worktree, clean_worktree_checker)
    identifier_blockers = live_identifier_blockers(
        host=host, operations=operations, invocation_id_for=invocation_id_for
    )
    blockers.extend(identifier_blockers)
    return not identifier_blockers


def require_clean_worktree(
    blockers: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    worktree: Path | None,
    clean_worktree_checker: Callable[[Path], dict[str, Any]],
) -> None:
    """Record the clean-worktree check: ``git status`` only, no host interaction, nothing written."""

    if worktree is None:
        blockers.append(
            {"code": "BLOCKED_DIRTY_WORKTREE", "message": "a clean dedicated worktree is required for live calls"}
        )
        return
    clean = clean_worktree_checker(worktree)
    checks.append({"name": "clean-worktree", "status": "PASS" if clean.get("clean") else "FAIL", "details": clean})
    if not clean.get("clean"):
        blockers.append({"code": "BLOCKED_DIRTY_WORKTREE", "message": "live runs require a clean dedicated worktree"})


@dataclass(frozen=True, slots=True)
class LoadedUsageNormalizer:
    adapter_id: str
    status: str
    artifact_format: str
    max_artifact_bytes: int
    digest: str
    parse_usage: Callable[..., NormalizedUsage]


def load_adapter_usage_normalizer(
    adapter_id: str,
    *,
    repository_root: Path | None = None,
) -> LoadedUsageNormalizer:
    """Load only the normalizer declared inside one adapter directory."""

    if not isinstance(adapter_id, str) or not _ADAPTER_ID.fullmatch(adapter_id):
        raise LifecycleError("invalid-adapter-id", "adapter id is invalid")
    root = (repository_root or ROOT).resolve()
    adapter_root = root / "adapters" / adapter_id
    descriptor_path = adapter_root / "adapter.descriptor.json"
    if not descriptor_path.is_file() or descriptor_path.is_symlink():
        raise LifecycleError("adapter-usage-normalizer-descriptor", "adapter descriptor is missing or unsafe")
    descriptor = _read_json_object(descriptor_path)
    if descriptor.get("adapterId") != adapter_id:
        raise LifecycleError("adapter-usage-normalizer-descriptor", "descriptor adapter id does not match the requested adapter")
    profile = descriptor.get("usageNormalization")
    validation = validate_usage_normalization_profile(profile, adapter_id=adapter_id, host=descriptor.get("host"))
    if validation["status"] != "PASS" or not isinstance(profile, dict) or profile.get("status") == "UNSUPPORTED":
        raise LifecycleError(
            "adapter-usage-normalizer-unavailable",
            "adapter does not declare a loadable usage normalizer",
            {"blockers": validation["blockers"]},
        )
    declared_path = root / profile["path"]
    expected_path = adapter_root / "usage_normalizer.py"
    if declared_path != expected_path or not _contained_regular_file(declared_path, adapter_root):
        raise LifecycleError("adapter-usage-normalizer-path", "normalizer path is outside its adapter boundary")
    module = _load_module(adapter_id, declared_path)
    parser = getattr(module, "parse_usage", None)
    if not callable(parser):
        raise LifecycleError("adapter-usage-normalizer-entrypoint", "normalizer must export parse_usage")
    return LoadedUsageNormalizer(
        adapter_id=adapter_id,
        status=profile["status"],
        artifact_format=profile["artifactFormat"],
        max_artifact_bytes=profile["maxArtifactBytes"],
        digest=sha256_hex(declared_path.read_bytes()),
        parse_usage=parser,
    )


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LifecycleError("adapter-usage-normalizer-descriptor", "adapter descriptor is unreadable") from error
    if not isinstance(value, dict):
        raise LifecycleError("adapter-usage-normalizer-descriptor", "adapter descriptor must be an object")
    return value


def _contained_regular_file(path: Path, adapter_root: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(adapter_root.resolve(strict=True))
    except (FileNotFoundError, ValueError, OSError):
        return False
    return path.is_file() and not path.is_symlink() and resolved == path.absolute()


def _load_module(adapter_id: str, path: Path) -> ModuleType:
    module_name = f"agent_lifecycle_adapter_{adapter_id.replace('-', '_')}_usage_normalizer"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise LifecycleError("adapter-usage-normalizer-load", "normalizer module cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
