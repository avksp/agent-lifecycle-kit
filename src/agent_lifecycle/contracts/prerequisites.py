"""Pure validation of prerequisite declarations, without reading evidence."""

from __future__ import annotations

from typing import Any

from agent_lifecycle.contracts.errors import LifecycleError
from agent_lifecycle.contracts.paths import normalize_git_revision, normalize_repo_path


def prerequisite_dependencies(manifest: dict[str, Any]) -> list[dict[str, str]]:
    """Validate the opt-in shape without reading evidence or mutating inputs."""
    extensions = manifest.get("extensions", {})
    if not isinstance(extensions, dict) or "prerequisiteAcceptance" not in extensions:
        return []
    policy = extensions["prerequisiteAcceptance"]
    if not isinstance(policy, dict) or set(policy) != {"required", "dependencies"}:
        _fail("shape-invalid", "prerequisiteAcceptance requires only required and dependencies")
    if not isinstance(policy["required"], bool) or not isinstance(policy["dependencies"], list):
        _fail("shape-invalid", "required must be boolean and dependencies must be an array")
    declared = manifest.get("dependsOn", [])
    if not isinstance(declared, list) or any(not _text(item) for item in declared):
        _fail("declarations-invalid", "dependsOn must contain nonempty package IDs")
    if len(set(declared)) != len(declared):
        _fail("declarations-invalid", "dependsOn contains duplicate package IDs")
    dependencies: list[dict[str, str]] = []
    packages: set[str] = set()
    paths: set[str] = set()
    for entry in policy["dependencies"]:
        _require_dependency(entry)
        package, path = entry["packageId"], entry["evidencePath"]
        if package not in declared:
            _fail("undeclared", "prerequisite package must appear in dependsOn")
        if package in packages or path.casefold() in paths:
            _fail("duplicate", "prerequisite packages and evidence paths must be unique")
        packages.add(package)
        paths.add(path.casefold())
        dependencies.append(dict(entry))
    if policy["required"] and packages != set(declared):
        _fail("missing", "required acceptance must cover every declared prerequisite")
    return dependencies


def _require_dependency(entry: Any) -> None:
    fields = {"packageId", "sourceRevision", "evidencePath", "sha256"}
    if not isinstance(entry, dict) or set(entry) != fields or any(not _text(entry[k]) for k in fields):
        _fail("entry-invalid", "prerequisite entry requires four nonempty identity fields")
    digest = entry["sha256"]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        _fail("entry-invalid", "prerequisite sha256 must be a lowercase byte digest")
    path = normalize_repo_path(entry["evidencePath"], label="prerequisite evidence")
    if path != entry["evidencePath"] or "{" in path or "}" in path:
        _fail("path-invalid", "prerequisite evidence must use a canonical concrete repository path")
    normalize_git_revision(entry["sourceRevision"], label="prerequisite source revision")


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _fail(reason: str, message: str) -> None:
    raise LifecycleError(f"prerequisite-acceptance-{reason}", message)
