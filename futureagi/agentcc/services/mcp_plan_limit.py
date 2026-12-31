"""Cloud plan limit enforcement for enabled gateway MCP servers (``mcp_servers_limit``).

Count limits are a Cloud-plan concept (Developer=5, Team=25, Business/Enterprise=unlimited).
Self-hosted OSS (no ``ee``) and self-hosted EE deployments remain uncapped.

Every shared config write path calls :func:`enforce_mcp_server_limit` under the
organization lock. It refuses only when the number of enabled MCP servers grows
past the organization's limit, so downgraded organizations can always disable,
remove, or edit existing servers.
"""

from __future__ import annotations

from types import SimpleNamespace

import structlog

from agentcc.models import AgentccOrgConfig
from tfc.capabilities import service as capability_service
from tfc.ee_gating import FeatureUnavailable
from tfc.licensing.types import DeploymentLocation

logger = structlog.get_logger(__name__)

MCP_SERVERS_LIMIT_RESOURCE = "mcp_servers_limit"
PLANS_UPGRADE_URL = "/dashboard/settings/pricing"


def enabled_mcp_server_ids(mcp: object) -> set[str]:
    """Return IDs of enabled MCP servers in a gateway ``mcp`` config section."""
    if not isinstance(mcp, dict):
        return set()
    servers = mcp.get("servers")
    if not isinstance(servers, dict):
        return set()
    enabled: set[str] = set()
    for server_id, cfg in servers.items():
        if not isinstance(server_id, str) or not server_id:
            continue
        if cfg is None:
            continue
        if isinstance(cfg, dict) and cfg.get("enabled", True) is False:
            continue
        enabled.add(server_id)
    return enabled


def _limit_reached_message(
    limit: object,
    wanted: int,
    *,
    plan: str | None = None,
    upgrade_plan: str | None = None,
) -> str:
    """What the customer reads. The plan check has a sentence too, but builds it
    from the name of the setting: "Mcp Servers Limit limit reached"."""
    your_plan = f"Your {plan.title()} plan" if plan else "Your plan"
    servers = "MCP server" if limit == 1 else "MCP servers"
    if plan and upgrade_plan == plan:
        next_step = "Contact us to raise this limit."
    else:
        target = f"to {upgrade_plan.title()}" if upgrade_plan else "your plan"
        next_step = f"Upgrade {target} to enable more."
    return (
        f"MCP server limit reached for your plan. {your_plan} allows {limit} "
        f"{servers}, and this change would enable {wanted}. {next_step}"
    )


def _org_for_limit_check(
    config: AgentccOrgConfig | None, org: object | None = None
) -> object | None:
    if org is not None:
        return org
    if config is None:
        return None
    fields_cache = getattr(getattr(config, "_state", None), "fields_cache", None)
    if isinstance(fields_cache, dict) and "organization" in fields_cache:
        cached_org: object = fields_cache["organization"]
        return cached_org
    org_id = getattr(config, "organization_id", None)
    if org_id is not None:
        return SimpleNamespace(id=org_id, pk=org_id)
    return None


def enforce_mcp_server_limit(
    active: AgentccOrgConfig | None,
    config: AgentccOrgConfig,
    *,
    org: object | None = None,
) -> None:
    """Refuse growing enabled MCP servers past the org's Cloud ``mcp_servers_limit``."""
    target_org = _org_for_limit_check(config, org)
    if target_org is None:
        return
    try:
        from ee.usage.deployment import DeploymentMode
    except ImportError:
        return
    if (
        not DeploymentMode.is_cloud()
        and capability_service.get_deployment_location() != DeploymentLocation.CLOUD
    ):
        return

    old_count = len(enabled_mcp_server_ids(active.mcp if active is not None else None))
    new_count = len(enabled_mcp_server_ids(config.mcp))
    if new_count <= old_count:
        return

    org_id = str(getattr(target_org, "id", getattr(target_org, "pk", "")) or "").strip()
    if not org_id:
        return

    increment = new_count - old_count

    # 1. Prefer Pricing V2 cloud entitlement check (Developer=5, Team=25, Business+=unlimited).
    try:
        from ee.cloud.billing import entitlements_v2 as ev2
    except ImportError:
        ev2 = None

    if ev2 is not None:
        try:
            result = ev2.check_v2_limit(
                target_org,
                MCP_SERVERS_LIMIT_RESOURCE,
                current_or_requested=old_count,
                increment=increment,
            )
        except Exception:
            logger.debug(
                "mcp_servers_v2_limit_check_unavailable",
                org_id=org_id,
                exc_info=True,
            )
            result = None
        if isinstance(result, dict):
            if not result.get("allowed", True):
                limit_val = result.get("limit")
                upgrade_plan = result.get("upgrade_plan") or "team"
                upgrade_url = result.get("upgrade_url") or PLANS_UPGRADE_URL
                error_code = result.get("error_code") or "PLAN_LIMIT_EXCEEDED"
                # The plan check also counts what is saved, which can be more.
                detail = _limit_reached_message(
                    limit_val,
                    max(new_count, int(result.get("requested") or 0)),
                    plan=result.get("plan"),
                    upgrade_plan=result.get("upgrade_plan"),
                )
                raise FeatureUnavailable(
                    MCP_SERVERS_LIMIT_RESOURCE,
                    detail=detail,
                    code=error_code,
                    upgrade_cta={"text": "View plans", "url": upgrade_url},
                    metadata={
                        "resource": MCP_SERVERS_LIMIT_RESOURCE,
                        "current_usage": new_count,
                        "limit": limit_val,
                        "upgrade_plan": upgrade_plan,
                        "upgrade_url": upgrade_url,
                    },
                )
            return

    # 2. Fallback to Entitlements.get_entitlement("mcp_servers_limit") when ee.cloud is absent.
    try:
        from ee.usage.services.entitlements import Entitlements

        limit_val = Entitlements.get_entitlement(
            org_id, MCP_SERVERS_LIMIT_RESOURCE, use_cache=False
        )
    except Exception:
        logger.debug(
            "mcp_servers_entitlement_limit_check_unavailable",
            org_id=org_id,
            exc_info=True,
        )
        return

    if (
        not isinstance(limit_val, bool)
        and isinstance(limit_val, int)
        and limit_val >= 0
        and new_count > limit_val
    ):
        raise FeatureUnavailable(
            MCP_SERVERS_LIMIT_RESOURCE,
            detail=_limit_reached_message(limit_val, new_count),
            code="PLAN_LIMIT_EXCEEDED",
            upgrade_cta={"text": "View plans", "url": PLANS_UPGRADE_URL},
            metadata={
                "resource": MCP_SERVERS_LIMIT_RESOURCE,
                "current_usage": new_count,
                "limit": limit_val,
                "upgrade_url": PLANS_UPGRADE_URL,
            },
        )
