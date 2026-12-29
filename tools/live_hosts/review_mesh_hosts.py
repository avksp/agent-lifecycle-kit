"""Closed Review Mesh command templates. No discovery, credentials or launch.

Only use the installed host catalog, never the project under review. The host
attests the absolute binary, selector-to-route mapping and scratch isolation.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.authority_io import read_authority_bytes
from agent_lifecycle.host_protocol.opencode_compatibility import model_arguments

if TYPE_CHECKING:
    from tools.live_hosts.review_mesh_runner import Route

_CATALOG = Path(__file__).resolve().parents[2] / "adapters/hosts.toml"
TEMPLATES = ("devin", "opencode")


def _require(ok: bool) -> None:
    if not ok:
        raise LifecycleError("review-host-command-invalid", "Expected a qualified review host command")


class ReviewCommand(NamedTuple):
    binary: Path
    version: str
    selector: str

    def arguments(self, route: Route) -> list[str]:
        _require(route.live is True and route.host in TEMPLATES and self.binary.is_absolute())
        _require(self.binary.name in (route.host, route.host + ".exe") and ".." not in self.binary.parts)
        _require(isinstance(self.selector, str) and 0 < len(self.selector) <= 128)
        try:
            catalog = tomllib.loads(read_authority_bytes(_CATALOG, max_bytes=4096).decode())
            spec = catalog[route.host]
        except (KeyError, OSError, ValueError):
            raise LifecycleError("review-host-catalog-unavailable", "Review transport profile unavailable") from None
        _require(isinstance(spec, dict) and set(catalog) == set(TEMPLATES) and spec.get("version") == self.version)
        if route.host == "devin":
            _require(
                spec == dict(version="3000.18.13", mode="in-process", permission="normal", export="review.atif.json")
            )
            _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", self.selector) is not None)
            return [
                str(self.binary),
                "-p",
                "--process-model",
                spec["mode"],
                "--sandbox",
                "--permission-mode",
                spec["permission"],
                "--respect-workspace-trust",
                "true",
                "--verbosity",
                "1",
                "--model",
                self.selector,
                "--export",
                spec["export"],
            ]
        _require(spec == dict(version="2.7.0", agent="alk-reviewer", format="json"))
        model = model_arguments(2, self.selector, route.effort)
        _require(model[-1] == self.selector)
        return [
            str(self.binary),
            "run",
            "--standalone",
            "--archived",
            # Otherwise OpenCode sends the review packet again to generate a title.
            "--title",
            "alk-review",
            "--agent",
            spec["agent"],
            "--format",
            spec["format"],
            *model,
        ]

    def check(self, route: Route, current: dict[str, Any]) -> None:
        _require(
            current.get("observedVersion") == self.version
            and current.get("modelSelector") == self.selector
            and current.get("modelAvailable") is True
            and current.get("exactStdinVerified") is True
        )
        if route.host == "opencode":
            _require(current.get("effectiveAgent") == "alk-reviewer")
