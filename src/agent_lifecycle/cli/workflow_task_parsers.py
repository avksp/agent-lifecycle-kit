"""Parser declarations for workflow task transitions and strategy adoption."""

from __future__ import annotations

import argparse

from agent_lifecycle.cli.progress_hooks import add_progress_hook_args
from agent_lifecycle.resources import builtin_profile_path

_BASELINE_PROFILE = builtin_profile_path("lifecycle-baselines.v1.json")
_MODEL_ROUTING_PROFILE = builtin_profile_path("model-routing-profile.v1.json")
_RISK_POLICY = builtin_profile_path("risk-execution-policy.v1.json")


def add_strategy_adoption_args(parser: argparse.ArgumentParser) -> None:
    """Add an immutable strategy path and independently supplied policy inputs."""

    parser.add_argument("--strategy")
    parser.add_argument("--strategy-risk", choices=["auto", "S0", "S1", "S2"], default="auto")
    parser.add_argument("--strategy-risk-policy", default=_RISK_POLICY)
    parser.add_argument("--strategy-routing-profile", default=_MODEL_ROUTING_PROFILE)
    parser.add_argument("--strategy-baseline-profile", default=_BASELINE_PROFILE)
    parser.add_argument("--strategy-host-model-profile")
    parser.add_argument("--strategy-descriptor")
    parser.add_argument("--strategy-capability-manifest")
    parser.add_argument("--strategy-project-profile")


def add_workflow_task_parsers(
    workflow_sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register task, snapshot, validation and budget transition parsers."""

    add_source_usage_prepare_parser(workflow_sub)
    preflight = workflow_sub.add_parser("task-preflight", help="Inspect task inventory and planned controller outputs")
    preflight.add_argument("--state", required=True)
    preflight.add_argument("--task", required=True)
    preflight.add_argument("--path", action="append", default=[], help="Additional planned controller output")
    preflight.add_argument("--review", help="Planned review output to compare with the attempt template")
    workflow_task = workflow_sub.add_parser("task-start")
    workflow_task.add_argument("--state", required=True)
    workflow_task.add_argument("--task", required=True)
    workflow_task.add_argument("--operation-id", required=True)
    workflow_task.add_argument("--expected-revision", required=True, type=int)
    workflow_task.add_argument("--source-revision", required=True)
    workflow_task.add_argument("--risk-profile")
    workflow_task.add_argument("--source-worktree", help="Linked source checkout path relative to the workflow package")
    add_strategy_adoption_args(workflow_task)
    workflow_task.add_argument("--reason", required=True)
    workflow_result = workflow_sub.add_parser("task-result")
    retained_result = workflow_sub.add_parser("task-result-register")
    for parser in (workflow_result, retained_result):
        parser.add_argument("--state", required=True)
        parser.add_argument("--task", required=True)
        parser.add_argument("--operation-id", required=True)
        parser.add_argument("--expected-revision", required=True, type=int)
        parser.add_argument("--source-revision", required=True)
        parser.add_argument("--result", required=True)
        parser.add_argument("--model-usage-receipt")
        parser.add_argument("--budget-targets")
        parser.add_argument("--reason", required=True)
    retained_result.add_argument("--registration-receipt", required=True)
    add_progress_hook_args(workflow_result)
    workflow_snapshot = workflow_sub.add_parser(
        "task-snapshot",
        help="compute task Git changes and content digests without mutating state",
        epilog=(
            "To create a phase packet, supply --manifest, --lock, "
            "--phase-packet-purpose and --phase-packet-out together."
        ),
    )
    workflow_snapshot.add_argument("--state", required=True, help="workflow state JSON path")
    workflow_snapshot.add_argument("--task", required=True, help="task identifier to snapshot")
    workflow_snapshot.add_argument("--out", help="write the snapshot to a new JSON file")
    workflow_snapshot.add_argument("--manifest", help="path to the plan manifest for the phase packet")
    workflow_snapshot.add_argument("--lock", help="path to the matching plan lock for the phase packet")
    workflow_snapshot.add_argument(
        "--phase-packet-purpose",
        choices=["IMPLEMENTATION", "TASK_AUDIT", "REMEDIATION"],
        help="select the context needed by the receiving agent",
    )
    workflow_snapshot.add_argument("--phase-packet-out", help="write the phase packet to a new JSON file")
    validation_select = workflow_sub.add_parser(
        "validation-select",
        help="select frozen validation check IDs without executing commands or mutating state",
    )
    validation_select.add_argument("--state", required=True, help="workflow state JSON path")
    validation_select.add_argument("--task", required=True, help="task identifier matching the snapshot")
    validation_select.add_argument("--manifest", required=True, help="frozen plan manifest input path")
    validation_select.add_argument("--lock", required=True, help="plan lock input path")
    validation_select.add_argument("--snapshot", required=True, help="task snapshot JSON input path")
    validation_select.add_argument("--out", help="write the selected checks to a new JSON file")
    workflow_budget = workflow_sub.add_parser(
        "budget-decision",
        help="pause a task after a budget overrun or apply a pending decision",
        description=(
            "To request a pause, the RUNNING task must exceed its route budget for billable tokens. "
            "Missing usage data alone does not require a pause. "
            "To pause, omit --action and supply "
            "--model-usage-receipt and --budget-policy. To apply a pending decision, supply "
            "--action and --decision-receipt. Use a new --receipt path for each step. "
            "This command does not increase the run budget or resume an interrupted review."
        ),
    )
    workflow_budget.add_argument("--state", required=True, help="workflow state file")
    workflow_budget.add_argument("--task", required=True, help="task ID for the affected attempt")
    workflow_budget.add_argument("--operation-id", required=True, help="unique ID for this state change")
    workflow_budget.add_argument(
        "--expected-revision",
        required=True,
        type=int,
        help="current workflow state revision",
    )
    workflow_budget.add_argument("--source-revision", required=True, help="source revision recorded in the run")
    workflow_budget.add_argument("--model-usage-receipt", help="usage receipt to check against the attempt limits")
    workflow_budget.add_argument("--budget-policy", help="pause input defining how to handle a budget overrun")
    workflow_budget.add_argument("--receipt", required=True, help="output path for the pending or applied decision")
    workflow_budget.add_argument(
        "--action",
        choices=["continue-same-route", "reroute-cheaper", "reroute-stronger", "split-task", "abort"],
        help="apply this action to the pending decision",
    )
    workflow_budget.add_argument("--decision-receipt", help="pending receipt written by the pause step")
    workflow_budget.add_argument("--route-decision", help="route decision file required for rerouting")
    workflow_budget.add_argument("--split-packet", help="split-task requires a split packet file")
    workflow_budget.add_argument(
        "--cap-deltas",
        help="continue-same-route requires a JSON file of limit changes but is unavailable. "
        "The decision stays pending.",
    )
    workflow_budget.add_argument("--operator-identity-hash", help="operator hash required to apply a manual decision")
    workflow_budget.add_argument("--reason", required=True, help="reason for the state change")
    workflow_budget_policy = workflow_sub.add_parser(
        "budget-policy-check",
        help="validate a budget overrun policy without changing workflow state",
    )
    workflow_budget_policy.add_argument("--policy", required=True, help="budget overrun policy JSON file to validate")


def add_source_usage_prepare_parser(workflow_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = workflow_sub.add_parser("source-usage-prepare")
    parser.add_argument("--phase", required=True, choices=["opening", "admission", "receipt"])
    for name in (
        "input",
        "owner-bindings",
        "opening-out",
        "out",
        "state",
        "manifest",
        "lock",
        "task",
        "operation-id",
        "source-revision",
        "actor-id",
        "expected-head-sha256",
        "window",
    ):
        parser.add_argument("--" + name)
    parser.add_argument("--expected-revision", type=int)


__all__ = ["add_strategy_adoption_args", "add_workflow_task_parsers"]
