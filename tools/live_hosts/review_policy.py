"""Resolve approved implementation review procedures without probing a provider."""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from tools.live_hosts.review_mesh_runner import Route

from agent_lifecycle.adapter_sessions.external_jobs import ProcessRunner
from agent_lifecycle.contracts import LifecycleError, canonical_digest, load_json_object, sha256_hex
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


class ProcedureFiles(NamedTuple):
    name: str
    skill: bytes
    boundary: bytes | None

    def instructions(self) -> bytes:
        return self.skill if self.boundary is None else self.skill + b"\n\n" + self.boundary

    def devin_rule(self) -> bytes:
        return b"---\ntrigger: always_on\n---\n" + self.instructions()

    def require_devin_delivery(self, export: bytes) -> None:
        """Check only system instructions. The capture reader verifies the user packet and terminal step."""
        steps = load_json_object(export, label="private Devin export").get("steps")
        if not isinstance(steps, list) or not all(type(step) is dict for step in steps):
            raise LifecycleError("review-procedure-invalid", "Invalid Devin steps")
        body = self.instructions().decode("utf-8")
        seen_user = False
        count = 0
        for step in steps:
            if step.get("source") == "user":
                seen_user = True
            if step.get("source") == "system":
                message = step.get("message")
                if type(message) is not str or (seen_user and body in message):
                    raise LifecycleError("review-procedure-invalid", "Unexpected Devin system instructions")
                count += message.count(body)
        if not seen_user or count != 1:
            raise LifecycleError("review-procedure-invalid", "Expected one installed procedure before the packet")


def _read(root: Path, name: str) -> ProcedureFiles:
    if name not in ("alk-verify", "ars-review-implementation"):
        raise LifecycleError("review-procedure-invalid", "Unknown review procedure")

    def read(relative: str) -> bytes:
        data = read_stable_repository_file(root, f"skills/{name}/{relative}", max_bytes=65536, label="review procedure")
        try:
            if data.decode("utf-8").strip():
                return data
        except UnicodeError:
            pass
        raise LifecycleError("review-procedure-invalid", "Expected UTF-8 review procedure")

    skill = read("SKILL.md")
    lines = skill.splitlines()
    if (
        lines[:2] != [b"---", b"name: " + name.encode()]
        or b"---" not in lines[2:]
        or not any(line.strip() for line in lines[lines.index(b"---", 2) + 1 :])
    ):
        raise LifecycleError("review-procedure-invalid", "Unexpected installed skill")
    boundary = read("references/boundary.md") if name == "ars-review-implementation" else None
    return ProcedureFiles(name, skill, boundary)


@dataclass(frozen=True)
class ReviewProcedure:
    """Bind private procedure inputs separately from the canonical assignment bytes."""

    root: Path
    files: ProcedureFiles
    runner: ProcessRunner

    @classmethod
    def load(cls, root: Path, name: str, runner: ProcessRunner) -> "ReviewProcedure":
        return cls(root, _read(root, name), runner)

    def digest(self) -> str:
        name, skill, boundary = self.files
        if not callable(self.runner) or self.files != _read(self.root, name):
            raise LifecycleError("review-procedure-invalid", "Installed review procedure changed")
        return canonical_digest(
            dict(name=name, skill=sha256_hex(skill), boundary=sha256_hex(boundary) if boundary else None)
        )

    def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.runner(*args, procedure=self.files, **kwargs)


@dataclass(frozen=True, kw_only=True)
class ReviewEngines:
    """Trusted isolated runners with the named procedure installed outside the packet."""

    author: Route
    builtin: ReviewProcedure
    ars: ReviewProcedure | None = None

    def select(
        self, root: Path, reviewer: Route, independence: dict[str, Any]
    ) -> tuple[ReviewProcedure, dict[str, str]]:
        pin = choose_review(root, self.author, reviewer, ars_available=self.ars is not None)
        if (
            independence["required"]
            and "host" in independence["requiredDimensions"]
            and self.author.host == reviewer.host
        ):
            raise LifecycleError("review-policy-invalid", "Profile requires different hosts")
        process = self.ars if pin["skill"] == "ars-review-implementation" else self.builtin
        if (
            type(process) is not ReviewProcedure
            or process.files.name != pin["skill"]
            or (process.root / "skills" / process.files.name).resolve().is_relative_to(root.resolve())
        ):
            raise LifecycleError("review-policy-invalid", "Expected a qualified review runner")
        pin["procedureDigest"] = process.digest()
        return process, pin
