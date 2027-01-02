"""Optional trusted host for one ordinary review-mesh assign packet.

The owner supplies stable private storage, original approval and journal.
Neither a CLI artifact nor a saved capture authorizes a new process.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.live_hosts.opencode_review import SessionReader
from tools.live_hosts.review_mesh_capture import (
    Model,
    capture_job,
    restore_capture,
    validate_fresh_session_store,
    validate_session_source,
)
from tools.live_hosts.review_mesh_hosts import ReviewCommand
from tools.live_hosts.review_mesh_owner import Capture, FileOwner
from tools.live_hosts.review_mesh_runner import Key, Observation, Route, review_job_request, run_bound_assignment
from tools.live_hosts.review_policy import ProcedureFiles, ReviewEngines, ReviewProcedure

from agent_lifecycle.adapter_sessions.external_jobs import ProcessRunner
from agent_lifecycle.adapter_sessions.process_admission import JournalPreparationAdmission
from agent_lifecycle.contracts import LifecycleError, canonical_digest, sha256_hex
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

    def qualified_runner(self, route: Route, profile: bytes, digest: str) -> tuple[ReviewProcedure, dict[str, Any]]:
        if self.engines is None:
            raise LifecycleError("review-policy-invalid", "Expected qualified implementation engines")
        policy = load_json_object(profile, label="approved profile")["crossCheckProfile"]["independencePolicy"]
        process, pin = self.engines.select(self.repository_root, route, policy)
        current = self.qualification()
        if route.host == "devin" and current.get("devinSoleRuleDigest") != sha256_hex(process.files.devin_rule()):
            raise LifecycleError("review-policy-invalid", "Expected sole active Devin rule")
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
    devin_approval: tuple[ProcedureFiles, bytes] | None = None

    def run(
        self,
        *,
        packet: bytes,
        profile: bytes,
        launch: Launch | None = None,
        usage_by_attempt: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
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

            procedure = None
            if implementation and route.host == "devin":
                if self.devin_approval is None:
                    raise LifecycleError("review-policy-invalid", "Missing original Devin approval")
                procedure, original = self.devin_approval
                approved = load_json_object(original, label="original qualification")
                if (
                    type(procedure) is not ProcedureFiles
                    or canonical_digest(approved) != digest
                    or approved.get("devinSoleRuleDigest") != sha256_hex(procedure.devin_rule())
                ):
                    raise LifecycleError("review-policy-invalid", "Changed original Devin approval")

            def admit() -> bool:
                if launch is None or launch.admit() is not True:
                    return False
                validate_session_source(route, launch.session_hash, launch.read_session)
                current = None
                if implementation:
                    _, current = launch.qualified_runner(route, profile, digest)
                elif launch.engines is not None:
                    raise LifecycleError("review-policy-invalid", "Expected ordinary implementation auditor")
                if launch.read_session is not None:
                    if current is None:
                        current = launch.qualification()
                        if canonical_digest(current) != digest:
                            raise LifecycleError("review-policy-invalid", "Expected approved review selection")
                    validate_fresh_session_store(current)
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

            def restore(raw: Capture) -> Observation:
                observation = restore_capture(
                    raw,
                    key=key,
                    model=self.model,
                    packet=wire,
                    job_root=self.job_root,
                    request=self.request,
                    preparation=self.preparation,
                    command=self.command,
                )
                if procedure is not None:
                    procedure.require_devin_delivery(raw.export)
                return observation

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
            bind,
            aliases=(self.model.label, self.model.uid),
            usage_by_attempt=usage_by_attempt,
            packet=packet,
            profile=profile,
            approved_digest=self.approved_digest,
            route=route,
        )
