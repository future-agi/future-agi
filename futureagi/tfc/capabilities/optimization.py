"""Deployment rules for prompt optimization and the prompt editor."""

from tfc.capabilities import service
from tfc.capabilities.registry import FEATURE_OPTIMIZATION
from tfc.licensing.types import DeploymentLocation

_EXISTING_RUN_TOOLS = {
    "list_optimization_runs",
    "get_optimization_run",
    "stop_optimization_run",
}


def uses_cloud_optimization_plan() -> bool:
    """Cloud retains its plan checks, including Improve and dataset history."""
    if not service.is_configured():
        from tfc.capabilities._bootstrap import _detect_location

        return _detect_location() == DeploymentLocation.CLOUD
    return service.get_deployment_location() == DeploymentLocation.CLOUD


def allows_unlicensed_run_tool(name: str, entitlement: str) -> bool:
    """Self-hosted users can inspect or stop existing runs with normal permissions."""
    return (
        entitlement == FEATURE_OPTIMIZATION.id
        and name in _EXISTING_RUN_TOOLS
        and not uses_cloud_optimization_plan()
    )


def check_self_hosted_optimization(*, activity: bool = False) -> None:
    """Check the installation license on paths without a Cloud plan gate."""
    from tfc.ee_gating import EEFeature, check_ee_feature

    if not uses_cloud_optimization_plan():
        check_ee_feature(EEFeature.OPTIMIZATION, activity=activity)
