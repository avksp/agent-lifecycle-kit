"""Load ownership evidence and expose shared manifest classification."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_lifecycle.contracts import read_json_object
from agent_lifecycle.contracts.ownership_report import (
    build_ownership_report_from_manifest,
    declared_ownership_paths,
    ownership_summary,
    report_has_category,
)

__all__ = [
    "build_ownership_report",
    "build_ownership_report_from_manifest",
    "declared_ownership_paths",
    "ownership_summary",
    "report_has_category",
]


def build_ownership_report(
    manifest_path: Path,
    paths: list[str],
    *,
    base: str | None = None,
    repository_root: Path | None = None,
) -> dict[str, Any]:
    manifest = read_json_object(manifest_path, label="plan manifest")
    return build_ownership_report_from_manifest(
        manifest,
        paths,
        manifest_path=manifest_path,
        base=base,
        repository_root=repository_root if repository_root is not None else Path.cwd(),
    )
