"""Optional trusted host for one ordinary review-mesh assign packet.

The owner supplies stable private storage, original approval and journal.
Neither a CLI artifact nor a saved capture authorizes a new process.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from tools.live_hosts.opencode_review import SessionReader
from tools.live_hosts.review_mesh_capture import Model, capture_job, restore_capture
from tools.live_hosts.review_mesh_hosts import ReviewCommand
from tools.live_hosts.review_mesh_owner import Capture, FileOwner
from tools.live_hosts.review_mesh_runner import Key, Route, review_job_request, run_bound_assignment
from tools.live_hosts.review_policy import ReviewEngines

from agent_lifecycle.adapter_sessions.external_jobs import ProcessRunner
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError, canonical_digest
from agent_lifecycle.contracts.canonical import load_json_object


@dataclass(frozen=True, kw_only=True)
class Launch:
    """Ephemeral host capabilities. Never needed to reimport a saved response."""

    repository_root: Path
    scratch: Path
    source_pins: dict[str, str]
    admit: Callable[[], bool]
    qualification: Callable[[], dict[str, Any]]
    isolated_runner: ProcessRunner
    engines: ReviewEngines | None = None
    session_hash: str | None = None
    read_session: SessionReader | None = None

    def qualified_runner(self, route: Route, profile: bytes, digest: str) -> tuple[ProcessRunner, dict[str, Any]]:
        if self.engines is None:
            raise LifecycleError("review-policy-invalid", "Expected qualified implementation engines")
        policy = load_json_object(profile, label="approved profile")["crossCheckProfile"]["independencePolicy"]
        process, pin = self.engines.select(self.repository_root, route, policy)
        current = self.qualification()
        if current.get("reviewPolicy") != pin or canonical_digest(current) != digest:
            raise LifecycleError("review-policy-invalid", "Expected approved review selection")
        return process, current


@dataclass(frozen=True, kw_only=True)
class HostRunner:
    root: Path
    access: Callable[[], bool]
    approved_digest: str
    model: Model
    command: ReviewCommand
    request: bytes
    job_root: Path
    preparation: JournalPreparationAdmission

    def run(self, *, packet: bytes, profile: bytes, launch: Launch | None = None) -> dict[str, Any]:
        """Accept CLI file bytes. Only the validated canonical packet reaches stdin."""
        route = self.model.route

        def bind(key: Key, wire: bytes) -> FileOwner:
            if not route.live or type(self.command) is not ReviewCommand or self.command.selector != self.model.uid:
                raise LifecycleError("review-host-command-invalid", "Original host command required")
            review_job_request(key, route, self.request)

            assignment = load_json_object(wire, label="approved packet")["assignment"]
            implementation = (
                assignment["mode"] == "implementation-audit-panel"
                and assignment["phase"] == "implementation-audit"
                and assignment["reviewer"]["role"] == "implementation-auditor"
            )
            digest = self.preparation.operation.route_qualification.digest

            def admit() -> bool:
                if launch is None or launch.admit() is not True:
                    return False
                if implementation:
                    launch.qualified_runner(route, profile, digest)
                elif launch.engines is not None:
                    raise LifecycleError("review-policy-invalid", "Expected ordinary implementation auditor")
                return True

            def dispatch(payload: bytes) -> Capture:
                if launch is None or payload != wire:
                    raise LifecycleError("review-host-launch-unavailable", "Missing authorized launch")
                process = launch.isolated_runner
                if launch.engines is not None:
                    process, _ = launch.qualified_runner(route, profile, digest)

                def qualify() -> dict[str, Any]:
                    if launch.engines is None:
                        return launch.qualification()
                    selected, current = launch.qualified_runner(route, profile, digest)
                    if selected is not process:
                        raise LifecycleError("review-policy-invalid", "Review engine changed")
                    return current

                return capture_job(
                    key=key,
                    packet=wire,
                    profile=profile,
                    route=route,
                    request=self.request,
                    source_pins=launch.source_pins,
                    argv=self.command,
                    repository_root=launch.repository_root,
                    job_root=self.job_root,
                    qualification=qualify,
                    preparation=self.preparation,
                    isolated_runner=process,
                    model=self.model,
                    scratch=launch.scratch,
                    session_hash=launch.session_hash,
                    read_session=launch.read_session,
                )

            restore = partial(
                restore_capture,
                key=key,
                model=self.model,
                packet=wire,
                job_root=self.job_root,
                request=self.request,
                preparation=self.preparation,
                command=self.command,
            )
            return FileOwner(
                self.root,
                key,
                wire,
                self.access,
                admit,
                dispatch,
                restore,
            )

        return run_bound_assignment(
            bind, packet=packet, profile=profile, approved_digest=self.approved_digest, route=route
        )
