"""Keep the S-tier contract independent of plan lock format versions."""

from __future__ import annotations

from typing import Any

from agent_lifecycle.contracts.errors import LifecycleError

TIER_REQUEST_SCHEMA = "agent-sdd-tier-resolution-request.v1"
_T_TIERS = ("T0", "T1", "T2")


def _mixed(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return "policy_version" in value or "policyVersion" in value or value.get("tier") in _T_TIERS


def incompatible_tier_policy(value: dict[str, Any]) -> bool:
    """Inspect only tier-bearing fields, never arbitrary extension or evidence data."""
    specification = value.get("specification")
    request = specification.get("tierResolutionRequest") if isinstance(specification, dict) else None
    if isinstance(request, dict) and request.get("schemaVersion", TIER_REQUEST_SCHEMA) != TIER_REQUEST_SCHEMA:
        return True
    return _mixed(specification) or _mixed_request(value) or (isinstance(request, dict) and _mixed_request(request))


def _mixed_request(value: dict[str, Any]) -> bool:
    resolution = value.get("tierResolution")
    rules = resolution.get("rules") if isinstance(resolution, dict) else None
    inputs = (value, resolution, value.get("modelRoute"), value.get("qualityFloorDecision"))
    if any(_mixed(item) for item in inputs):
        return True
    for tiers in (value.get("profiles"), value.get("tiers"), rules):
        if not isinstance(tiers, dict):
            continue
        if _mixed(tiers) or any(name in tiers for name in _T_TIERS):
            return True
        if any(_mixed(tiers.get(t)) for t in ("S0", "S1", "S2")):
            return True
    return False


def require_s_tier_policy(*values: dict[str, Any] | None) -> None:
    if any(incompatible_tier_policy(value) for value in values if value is not None):
        raise LifecycleError("tier-policy-unsupported", "S-tier inputs cannot select a different tier policy")
