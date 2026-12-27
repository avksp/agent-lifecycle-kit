"""Read-only workflow command entry points."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from agent_lifecycle.workflow.query import status


def dispatch_workflow_query(args: argparse.Namespace) -> dict[str, Any]:
    state_path = Path(args.state)
    if args.workflow_command == "next":
        action: dict[str, Any] = status(state_path, full=True)["nextAction"]
        return action
    payload = status(state_path, full=args.full)
    prefix = getattr(args, "digest_prefix_length", None)
    if prefix is None:
        return payload

    from agent_lifecycle.reporting.change_summary import build_digest_display_view

    return build_digest_display_view(payload, minimum_length=prefix)
