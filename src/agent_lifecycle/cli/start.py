"""Root unified lifecycle start command."""

from __future__ import annotations

import argparse
import unicodedata
from pathlib import Path
from typing import Any

from agent_lifecycle.adapter_sessions import start_lifecycle
from agent_lifecycle.cli.project import discover_project_profile
from agent_lifecycle.contracts import LifecycleError, write_json_create
from agent_lifecycle.contracts.authority_io import authority_location
from agent_lifecycle.contracts.ownership_paths import output_path_exists
from agent_lifecycle.project import load_project_preset, merge_preset_defaults


def check_start_outputs(candidate: str | None, receipt: str | None) -> None:
    """Check the requested pair before delegation. Exclusive creation still guards each write."""
    if not candidate or not receipt:
        return
    paths = []
    for flag, name in (("--candidate-out", candidate), ("--out", receipt)):
        path = Path(name)
        if path.anchor == "//":
            raise LifecycleError("start-output-conflict", f"Use a single leading slash for {flag}.")
        root, relative = authority_location(path)
        info = root.stat()
        if output_path_exists(root, relative, (info.st_dev, info.st_ino)):
            raise LifecycleError("start-output-conflict", f"{flag} already exists. Choose a new output path.")
        paths.append(Path(unicodedata.normalize("NFC", str(root / relative)).casefold()))
    left, right = paths
    if left.is_relative_to(right) or right.is_relative_to(left):
        raise LifecycleError("start-output-conflict", "Choose separate file paths for --candidate-out and --out.")


def dispatch_start(args: argparse.Namespace, remainder: list[str]) -> dict[str, Any]:
    """Delegate the public start command to adapter-session composition."""

    if remainder:
        raise LifecycleError("start-argument-unknown", f"unknown start arguments: {' '.join(remainder)}")
    project_root = Path.cwd().resolve(strict=True)
    project_profile, profile_path = discover_project_profile(
        project_root=project_root,
        explicit_path=args.project_profile,
        disabled=args.no_project_profile,
    )
    if getattr(args, "preset", None):
        preset = load_project_preset(args.preset, project_root=project_root)
        project_profile = merge_preset_defaults(project_profile, preset, project_root=project_root)
    adapter_id = args.adapter if args.adapter and args.adapter.strip() else None
    defaults = project_profile or {}
    if not (adapter_id or defaults.get("defaultAdapter") or defaults.get("policies", {}).get("executionBindings")):
        raise LifecycleError(
            "start-adapter-required",
            "Provide --adapter, a project default adapter or approved stage bindings",
            {"initCommand": "agent-lifecycle project profile init --out .alk/project-profile.json"},
        )
    check_start_outputs(args.candidate_out, args.out)
    payload = start_lifecycle(
        adapter_id=adapter_id,
        mode=args.mode,
        stage=getattr(args, "stage", None),
        binding_id=getattr(args, "binding", None),
        task_file=Path(args.task_file) if args.task_file else None,
        task_text=args.task_text,
        resume_session_id=args.resume_session_id,
        candidate_out=Path(args.candidate_out) if args.candidate_out else None,
        descriptor_path=Path(args.descriptor) if args.descriptor else None,
        session_root=Path(args.session_root) if args.session_root else None,
        state_path=Path(args.state) if args.state else None,
        lock_path=Path(args.lock) if args.lock else None,
        task_id=args.task,
        operation_id=args.operation_id,
        expected_revision=args.expected_revision,
        source_revision=args.source_revision,
        max_input_bytes=args.max_input_bytes,
        target_tokens=args.target_tokens,
        package_id=args.package_id,
        requested_risk=args.risk,
        risk_policy_path=Path(args.risk_policy),
        routing_profile_path=Path(args.routing_profile),
        baseline_profile_path=Path(args.baseline_profile),
        host_model_profile_path=Path(args.host_model_profile) if args.host_model_profile else None,
        launch=args.launch,
        host_launch_profile_path=Path(args.host_launch_profile) if args.host_launch_profile else None,
        project_profile=project_profile,
        project_profile_path=profile_path,
        project_root=project_root,
        strategy_out_path=Path(args.strategy_out) if args.strategy_out else None,
    )
    if args.risk_profile_out:
        profile = _risk_profile(payload)
        if profile is None:
            raise LifecycleError(
                "start-risk-profile-unavailable",
                "--risk-profile-out requires a successful managed implement projection",
            )
        write_json_create(Path(args.risk_profile_out), profile)
    if args.out:
        write_json_create(Path(args.out), payload)
    return payload


def _risk_profile(payload: dict[str, Any]) -> dict[str, Any] | None:
    delegate = payload.get("delegate")
    if not isinstance(delegate, dict):
        return None
    profile = delegate.get("riskExecutionProfile")
    return profile if isinstance(profile, dict) else None
