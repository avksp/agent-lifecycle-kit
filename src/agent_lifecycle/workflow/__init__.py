"""Durable workflow controller primitives, loaded on first use."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from agent_lifecycle.workflow.query import next_action as _project_next_action

if TYPE_CHECKING:
    from agent_lifecycle.workflow.authorization import authorize_execution as authorize_execution
    from agent_lifecycle.workflow.authorization import renew_execution_authorization as renew_execution_authorization
    from agent_lifecycle.workflow.bug_forensics_gates import bug_forensics_activated as bug_forensics_activated
    from agent_lifecycle.workflow.bug_forensics_gates import (
        build_bug_forensics_gate_receipt as build_bug_forensics_gate_receipt,
    )
    from agent_lifecycle.workflow.bug_forensics_gates import (
        require_bug_forensics_gate_pass as require_bug_forensics_gate_pass,
    )
    from agent_lifecycle.workflow.bug_forensics_gates import (
        validate_bug_forensics_gate_receipt as validate_bug_forensics_gate_receipt,
    )
    from agent_lifecycle.workflow.checkpoint_gate import invoke_checkpoint_gate as invoke_checkpoint_gate
    from agent_lifecycle.workflow.checkpoint_gate import (
        normalize_context_checkpoint_policy as normalize_context_checkpoint_policy,
    )
    from agent_lifecycle.workflow.continuation_batch import continue_workflow_batch as continue_workflow_batch
    from agent_lifecycle.workflow.controller import accept_task as accept_task
    from agent_lifecycle.workflow.controller import adopt_plan as adopt_plan
    from agent_lifecycle.workflow.controller import apply_budget_decision as apply_budget_decision
    from agent_lifecycle.workflow.controller import apply_final_audit_outcome as apply_final_audit_outcome
    from agent_lifecycle.workflow.controller import apply_task_review_outcome as apply_task_review_outcome
    from agent_lifecycle.workflow.controller import block_run as block_run
    from agent_lifecycle.workflow.controller import check_lineage as check_lineage
    from agent_lifecycle.workflow.controller import commit_task_result as commit_task_result
    from agent_lifecycle.workflow.controller import continue_workflow as continue_workflow
    from agent_lifecycle.workflow.controller import finalize_run as finalize_run
    from agent_lifecycle.workflow.controller import pause_for_budget_decision as pause_for_budget_decision
    from agent_lifecycle.workflow.controller import pause_for_external_action as pause_for_external_action
    from agent_lifecycle.workflow.controller import resolve_blocker as resolve_blocker
    from agent_lifecycle.workflow.controller import resume_external_action as resume_external_action
    from agent_lifecycle.workflow.controller import rework_task as rework_task
    from agent_lifecycle.workflow.controller import select_auto_budget_action as select_auto_budget_action
    from agent_lifecycle.workflow.controller import start_execution as start_execution
    from agent_lifecycle.workflow.controller import start_task as start_task
    from agent_lifecycle.workflow.controller import validate_budget_exceeded_policy as validate_budget_exceeded_policy
    from agent_lifecycle.workflow.final_proof_integrity import proof_integrity_required as proof_integrity_required
    from agent_lifecycle.workflow.final_proof_integrity import (
        validate_final_proof_integrity as validate_final_proof_integrity,
    )
    from agent_lifecycle.workflow.initialization import initialize_workflow_state as initialize_workflow_state
    from agent_lifecycle.workflow.initialization import migrate_workflow_state as migrate_workflow_state
    from agent_lifecycle.workflow.leases import build_worker_lease_receipt as build_worker_lease_receipt
    from agent_lifecycle.workflow.leases import classify_lease_status as classify_lease_status
    from agent_lifecycle.workflow.leases import require_worker_lease_receipt_pass as require_worker_lease_receipt_pass
    from agent_lifecycle.workflow.leases import validate_worker_lease_receipt as validate_worker_lease_receipt
    from agent_lifecycle.workflow.query import status as status
    from agent_lifecycle.workflow.risk_execution_gate import clear_task_risk_profile as clear_task_risk_profile
    from agent_lifecycle.workflow.risk_execution_gate import validate_attempt_risk_usage as validate_attempt_risk_usage
    from agent_lifecycle.workflow.risk_execution_gate import validate_task_risk_profile as validate_task_risk_profile
    from agent_lifecycle.workflow.run import run_workflow_step as run_workflow_step
    from agent_lifecycle.workflow.run_transitions import cancel_run as cancel_run
    from agent_lifecycle.workflow.sandbox_policy import (
        build_sandbox_requirement_policy as build_sandbox_requirement_policy,
    )
    from agent_lifecycle.workflow.sandbox_policy import (
        require_task_sandbox_evidence_pass as require_task_sandbox_evidence_pass,
    )
    from agent_lifecycle.workflow.sandbox_policy import sandbox_evidence_required as sandbox_evidence_required
    from agent_lifecycle.workflow.sandbox_policy import validate_task_sandbox_evidence as validate_task_sandbox_evidence

    run_managed_lifecycle_step = run_workflow_step

# Import the same-named submodule before binding the public callable.
import_module("agent_lifecycle.workflow.next_action")
next_action = _project_next_action

# Load only the module that defines a requested public export. A read-only
# projection can therefore import workflow.query without loading the controller.
_EXPORTS_BY_MODULE = (
    (
        lambda: import_module("agent_lifecycle.workflow.authorization"),
        ("authorize_execution", "renew_execution_authorization"),
    ),
    (
        lambda: import_module("agent_lifecycle.workflow.bug_forensics_gates"),
        (
            "bug_forensics_activated",
            "build_bug_forensics_gate_receipt",
            "require_bug_forensics_gate_pass",
            "validate_bug_forensics_gate_receipt",
        ),
    ),
    (
        lambda: import_module("agent_lifecycle.workflow.checkpoint_gate"),
        ("invoke_checkpoint_gate", "normalize_context_checkpoint_policy"),
    ),
    (lambda: import_module("agent_lifecycle.workflow.continuation_batch"), ("continue_workflow_batch",)),
    (
        lambda: import_module("agent_lifecycle.workflow.controller"),
        (
            "accept_task",
            "adopt_plan",
            "apply_budget_decision",
            "apply_final_audit_outcome",
            "apply_task_review_outcome",
            "block_run",
            "check_lineage",
            "commit_task_result",
            "continue_workflow",
            "finalize_run",
            "pause_for_budget_decision",
            "pause_for_external_action",
            "resolve_blocker",
            "resume_external_action",
            "rework_task",
            "select_auto_budget_action",
            "start_execution",
            "start_task",
            "validate_budget_exceeded_policy",
        ),
    ),
    (
        lambda: import_module("agent_lifecycle.workflow.final_proof_integrity"),
        ("proof_integrity_required", "validate_final_proof_integrity"),
    ),
    (
        lambda: import_module("agent_lifecycle.workflow.initialization"),
        ("initialize_workflow_state", "migrate_workflow_state"),
    ),
    (
        lambda: import_module("agent_lifecycle.workflow.leases"),
        (
            "build_worker_lease_receipt",
            "classify_lease_status",
            "require_worker_lease_receipt_pass",
            "validate_worker_lease_receipt",
        ),
    ),
    (lambda: import_module("agent_lifecycle.workflow.query"), ("status",)),
    (
        lambda: import_module("agent_lifecycle.workflow.risk_execution_gate"),
        ("clear_task_risk_profile", "validate_attempt_risk_usage", "validate_task_risk_profile"),
    ),
    (lambda: import_module("agent_lifecycle.workflow.run"), ("run_managed_lifecycle_step", "run_workflow_step")),
    (lambda: import_module("agent_lifecycle.workflow.run_transitions"), ("cancel_run",)),
    (
        lambda: import_module("agent_lifecycle.workflow.sandbox_policy"),
        (
            "build_sandbox_requirement_policy",
            "require_task_sandbox_evidence_pass",
            "sandbox_evidence_required",
            "validate_task_sandbox_evidence",
        ),
    ),
)
_EXPORT_LOADERS = {name: load for load, names in _EXPORTS_BY_MODULE for name in names}

__all__ = sorted((*_EXPORT_LOADERS, "next_action"))


def __getattr__(name: str) -> Any:
    load = _EXPORT_LOADERS.get(name)
    if load is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # Preserve the identity of the transitional runner alias.
    source_name = "run_workflow_step" if name == "run_managed_lifecycle_step" else name
    value = getattr(load(), source_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()).union(__all__))
