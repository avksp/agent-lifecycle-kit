"""Changed-file to frozen write-set ownership report."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.ownership_paths import (
    is_under_authority_path,
    normalize_authority_path,
    observed_authority_paths,
    ownership_comparisons,
    require_manifest_authority_paths,
)
from agent_lifecycle.contracts.paths import normalize_repo_path


def build_ownership_report_from_manifest(
    manifest: dict[str, Any],
    paths: list[str],
    *,
    manifest_path: Path | None = None,
    managed: bool = False,
    base: str | None = None,
    repository_root: Path | None = None,
) -> dict[str, Any]:
    """Classify changed paths against an already loaded frozen manifest."""

    require_manifest_authority_paths(manifest, operation_root=repository_root)
    classifiers = _classifiers(manifest, manifest_path, repository_root=repository_root)
    if managed:
        # Only the workflow's verified inventory can assign controller authority.
        classifiers.update(manifestPath=None, planArtifactRoot=None, managed=True)
    observed = observed_authority_paths(paths, operation_root=repository_root)
    with ownership_comparisons(repository_root) as under:
        entries = [_classify_path(path, classifiers, under, repository_root is not None) for path in observed]
    return {
        "schemaVersion": "agent-ownership-report.v1",
        "packageId": manifest.get("package", {}).get("id"),
        "planRevision": manifest.get("planRevision"),
        "planStatus": manifest.get("status"),
        "base": base,
        "summary": ownership_summary(entries),
        "entries": entries,
    }


def ownership_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    categories = Counter(entry["category"] for entry in entries)
    owners = Counter(owner for entry in entries for owner in entry.get("owners", []))
    return {
        "total": len(entries),
        "byCategory": dict(sorted(categories.items())),
        "byOwner": dict(sorted(owners.items())),
    }


def report_has_category(report: dict[str, Any], categories: set[str]) -> bool:
    return any(entry.get("category") in categories for entry in report.get("entries", []))


def declared_ownership_paths(manifest: dict[str, Any]) -> list[str]:
    """Return literal workstream ownership paths for read-only projections."""

    classifiers = _classifiers(manifest, None)
    paths = {path for roots in classifiers["workstreams"].values() for path in roots}
    return sorted(paths)


def _policy_paths(row: dict[str, Any], key: str, prefix: str) -> list[str]:
    entries = _list_value(row.get(key))
    if key == "leadOwned":
        entries = [item.get("path") for item in entries if isinstance(item, dict)]
    return [normalize_authority_path(path, label=f"{prefix}{key} path") for path in entries if isinstance(path, str)]


def _classifiers(
    manifest: dict[str, Any], manifest_path: Path | None, *, repository_root: Path | None = None
) -> dict[str, Any]:
    package = manifest.get("package")
    plan_root = package.get("planArtifactRoot") if isinstance(package, dict) else None
    rows = [row for row in _list_value(manifest.get("workstreams")) if isinstance(row, dict)]
    manifest_rel = _repo_relative(manifest_path, repository_root=repository_root)
    plan_rel = normalize_authority_path(plan_root, label="planArtifactRoot") if isinstance(plan_root, str) else None
    policy = {}
    for key in ("leadOwned", "readOnly", "forbiddenWrites"):
        paths = _policy_paths(manifest, key, "")
        for row in rows:
            paths.extend(_policy_paths(row, key, "workstream "))
        policy[key] = paths
    return {
        "manifestPath": manifest_rel,
        "planArtifactRoot": plan_rel,
        **policy,
        "workstreams": {
            row["id"]: [
                normalize_authority_path(path, label="workstream write path")
                for path in _list_value(row.get("writes"))
                if isinstance(path, str)
            ]
            for row in rows
            if isinstance(row.get("id"), str)
        },
    }


def _classify_path(
    path: str, classifiers: dict[str, Any], under: Callable[[str, str], bool], runtime: bool
) -> dict[str, Any]:
    normalized = normalize_repo_path(path)
    manifest_path = classifiers["manifestPath"]
    if (
        isinstance(manifest_path, str)
        and normalized.count("/") == manifest_path.count("/")
        and under(normalized, manifest_path)
    ):
        return _entry(normalized, "plan-authority", ["controller"])
    plan_root = classifiers["planArtifactRoot"]
    if isinstance(plan_root, str) and under(normalized, plan_root):
        return _entry(normalized, "plan-authority", ["controller"])
    lead = [root for root in classifiers["leadOwned"] if under(normalized, root)]
    if lead and not classifiers.get("managed"):
        return _entry(normalized, "lead-owned", ["controller"], matched=lead)
    for key, category in (("forbiddenWrites", "forbidden"), ("readOnly", "read-only")):
        matched = [root for root in classifiers[key] if under(normalized, root)]
        if matched:
            return _entry(normalized, category, [], matched=matched)
    if lead:
        return _entry(normalized, "lead-owned", ["controller"], matched=lead)
    return _workstream_entry(normalized, classifiers["workstreams"], under, runtime)


def _workstream_entry(
    normalized: str, workstreams: dict[str, list[str]], under: Callable[[str, str], bool], runtime: bool
) -> dict[str, Any]:
    owners = []
    for owner, roots in workstreams.items():
        for root in roots:
            if not under(normalized, root):
                continue
            if runtime and not is_under_authority_path(normalized, root):
                raise LifecycleError("ambiguous-authority-path", "filesystem alias would broaden a write grant")
            if owner not in owners:
                owners.append(owner)
    if owners:
        return _entry(normalized, "workstream-owned", owners)
    return _entry(normalized, "unowned", [])


def _entry(
    path: str,
    category: str,
    owners: list[str],
    *,
    matched: list[str] | None = None,
) -> dict[str, Any]:
    value = {"path": path, "category": category, "owners": owners}
    if matched:
        value["matched"] = matched
    return value


def _repo_relative(path: Path | None, *, repository_root: Path | None = None) -> str | None:
    if path is None:
        return None
    try:
        root = repository_root if repository_root is not None else Path.cwd()
        return normalize_repo_path(path.absolute().relative_to(root.absolute()).as_posix())
    except ValueError:
        return None


def _list_value(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []
