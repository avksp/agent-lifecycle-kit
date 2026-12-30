"""Resolve approved implementation review procedures without probing a provider."""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.live_hosts.review_mesh_runner import Route

from agent_lifecycle.adapter_sessions.external_jobs import ProcessRunner
from agent_lifecycle.contracts import LifecycleError
from agent_lifecycle.contracts.paths import read_stable_repository_file


def choose_review(root: Path, author: Route, reviewer: Route, *, ars_available: bool) -> dict[str, str]:
    try:
        raw = read_stable_repository_file(root, ".alk/config.toml", max_bytes=65536, label="project config")
        review = tomllib.loads(raw.decode("utf-8")).get("review", {})
    except (OSError, ValueError, LifecycleError, RecursionError):
        raise LifecycleError("review-policy-invalid", "Invalid review configuration") from None
    if type(review) is not dict or review.keys() - {"engine", "cross_review"}:
        raise LifecycleError("review-policy-invalid", "Invalid review settings")
    engine = review.get("engine", "auto")
    cross = review.get("cross_review", "different_model")
    if (
        engine not in ("auto", "ars", "builtin")
        or cross not in ("different_host", "different_model")
        or type(ars_available) is not bool
        or (engine == "ars" and not ars_available)
        or any(type(r) is not Route or r.live is not True for r in (author, reviewer))
        or author.model == reviewer.model
        or (cross == "different_host" and author.host == reviewer.host)
    ):
        raise LifecycleError("review-policy-invalid", "Expected independent available review")
    return dict(
        engine=engine,
        crossReview=cross,
        skill="ars-review-implementation" if engine != "builtin" and ars_available else "alk-verify",
        authorDigest=author.digest(),
        reviewerDigest=reviewer.digest(),
    )


@dataclass(frozen=True, kw_only=True)
class ReviewEngines:
    """Trusted isolated runners with the named procedure installed outside the packet."""

    author: Route
    builtin: ProcessRunner
    ars: ProcessRunner | None = None

    def select(self, root: Path, reviewer: Route, independence: dict[str, Any]) -> tuple[ProcessRunner, dict[str, str]]:
        pin = choose_review(root, self.author, reviewer, ars_available=self.ars is not None)
        if (
            independence["required"]
            and "host" in independence["requiredDimensions"]
            and self.author.host == reviewer.host
        ):
            raise LifecycleError("review-policy-invalid", "Profile requires different hosts")
        process = self.ars if pin["skill"] == "ars-review-implementation" else self.builtin
        if not callable(process):
            raise LifecycleError("review-policy-invalid", "Expected a qualified review runner")
        return process, pin
