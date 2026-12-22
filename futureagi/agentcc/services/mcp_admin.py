"""MCP admin reads and the tool playground, for one org (plan section 5, M6).

Every answer is about the org's own servers, the ``mcp.servers`` of its active
config. Until M9 the gateway keeps one registry for every org, so anything it
returns that is not attributed to one of those servers is left out. Such a
gateway builds that registry from its own config file, never from an org's
servers, so a status that is not org-scoped (no ``org_enabled``) counts as no
org servers: the status reads as disabled with ``reason``
``gateway_not_org_scoped``, every list is empty, and the playground raises
``NoMCPServers``.

A gateway that runs with MCP off registers no ``/-/mcp/*`` route and answers
404. The status then reads as disabled with ``reason`` ``gateway_mcp_disabled``
for every org, and a list read or the playground raises ``MCPDisabled``. Any
other gateway failure stays an error: ``gateway_unreachable`` on the status,
``GatewayClientError`` from a list read or the playground.
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import structlog

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.gateway_admin import mcp as gateway_mcp
from agentcc.services.gateway_client import GatewayClientError

if TYPE_CHECKING:
    from accounts.models import Organization

logger = structlog.get_logger(__name__)

MCP_TOOL_NOT_FOUND = "mcp_tool_not_found"
MCP_TOOL_NOT_FOUND_MESSAGE = "MCP tool not found."
NO_MCP_SERVERS_MESSAGE = "No MCP servers configured for this org"
# Try a tool refused by the organization's MCP access default (the gateway's
# tool_denied with rule access.default): the reason, held here, never the
# gateway's or the upstream's text.
MCP_ACCESS_DEFAULT_DENY = "mcp_access_default_deny"
MCP_ACCESS_DEFAULT_DENY_MESSAGE = (
    "This tool was refused: the organization's MCP access default (access.default) is Deny. "
    "An Owner or Admin can allow this tool in Gateway > MCP > Virtual servers by setting "
    "a virtual server that serves it as the organization default, or change the MCP access "
    "default through the org-config API."
)
# Try a tool on a tool its virtual server holds for an approval (the gateway's
# approval_required): the admin's call asks for no approval, so the tool did
# not run and nothing waits under MCP > Approvals for it.
MCP_APPROVAL_REQUIRED = "mcp_approval_required"
MCP_APPROVAL_REQUIRED_MESSAGE = (
    "This tool needs an approval before it runs, so Try a tool cannot run it. "
    "Agents' calls to it wait for an approval under MCP > Approvals."
)
GATEWAY_MCP_DISABLED = "gateway_mcp_disabled"
GATEWAY_MCP_DISABLED_MESSAGE = "MCP is turned off for this deployment."
GATEWAY_NOT_ORG_SCOPED = "gateway_not_org_scoped"
GATEWAY_UNREACHABLE = "gateway_unreachable"
GATEWAY_UNREACHABLE_MESSAGE = "The gateway could not be reached for MCP data."


class MCPToolNotFound(Exception):
    """The tool is unknown, or its server is not one of the org's.

    Both get the same answer, so a caller learns nothing about other orgs.
    """


class NoMCPServers(Exception):
    """The org has no MCP servers configured."""


class MCPDisabled(Exception):
    """The deployment runs with MCP off: the gateway has no MCP admin routes."""


def org_server_ids(organization: "Organization | None") -> frozenset[str]:
    """The ids of the org's MCP servers, from its active config.

    A stored ``mcp`` or ``servers`` value that is not an object (a legacy or
    hand-edited row) counts as no servers.
    """
    if organization is None:
        return frozenset()
    servers = _active_mcp(organization).get("servers")
    return frozenset(servers) if isinstance(servers, dict) else frozenset()


def _active_mcp(organization: "Organization") -> dict[str, Any]:
    """The ``mcp`` section of the org's active config; {} when there is none
    or it is not an object."""
    config = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True, deleted=False
        )
        .only("mcp")
        .first()
    )
    mcp = config.mcp if config else None
    return mcp if isinstance(mcp, dict) else {}


def _connector_virtual_server(organization: "Organization", server_id: str) -> str:
    """The id of the virtual server the connector catalog wrote for the
    catalog server ``server_id``: the one under the server's own id that has
    it as a member, as the catalog's read finds it. "" for a server the
    organization added itself, and for a connector whose own virtual server
    is gone."""
    from agentcc.contracts.gateway_admin import MCPServerOrgConfig
    from agentcc.services.config_push import field_input_names

    mcp = _active_mcp(organization)
    servers = mcp.get("servers")
    server = servers.get(server_id) if isinstance(servers, dict) else None
    keys = field_input_names(MCPServerOrgConfig, "catalog_ref")
    if not isinstance(server, dict) or not any(server.get(key) for key in keys):
        return ""
    virtual_servers = mcp.get("virtual_servers")
    own = virtual_servers.get(server_id) if isinstance(virtual_servers, dict) else None
    members = own.get("members") if isinstance(own, dict) else None
    if (
        not isinstance(own, dict)
        or not isinstance(members, list)
        or server_id not in members
    ):
        return ""
    vs_id = own.get("id")
    return vs_id if isinstance(vs_id, str) else ""


def org_status(organization: "Organization | None") -> dict[str, Any]:
    """The org's MCP status: ``enabled``, its own servers and its own counts.

    When the gateway answers 404 (its MCP is off) or cannot be reached, the
    status is disabled with ``reason`` ``gateway_mcp_disabled`` or
    ``gateway_unreachable``, and lists no server; when its status is not
    org-scoped, the reason is ``gateway_not_org_scoped``. The gateway is asked
    even for an org with no MCP server, so that org also learns that MCP is
    off; with MCP on and an org-scoped status, such an org reads as disabled
    with no reason, as before.
    """
    if organization is None:
        return _disabled_status()
    servers = org_server_ids(organization)
    org_id = str(organization.id)
    try:
        status = gateway_mcp.get_status(org_id)
    except GatewayClientError as e:
        # M9 returns org_not_found until an organization's first configuration
        # reaches its pool. That proves the MCP route exists, not that MCP is
        # disabled. A genuinely empty organization may browse and connect its
        # first app; missing gateway state for saved servers remains an error.
        if not servers and e.status_code == 404 and e.error_code == "org_not_found":
            return _disabled_status()
        reason = GATEWAY_MCP_DISABLED if _is_mcp_off(e) else GATEWAY_UNREACHABLE
        logger.warning(
            "mcp_status_unavailable", org_id=org_id, reason=reason, error=str(e)
        )
        return {**_disabled_status(), "reason": reason}
    if not gateway_mcp.is_org_scoped_status(status):
        return {**_disabled_status(), "reason": GATEWAY_NOT_ORG_SCOPED}
    if not servers:
        return _disabled_status()

    raw_srv = status.get("servers")
    own = [
        s
        for s in (raw_srv if isinstance(raw_srv, list) else [])
        if isinstance(s, dict) and s.get("server_id") in servers
    ]
    enabled = status.get("enabled") is True and status.get("org_enabled") is not False
    resources = (
        _counted_items(gateway_mcp.list_resources, org_id, servers) if enabled else []
    )
    prompts = (
        _counted_items(gateway_mcp.list_prompts, org_id, servers) if enabled else []
    )
    return {
        "enabled": enabled,
        # Sessions belong to no server; the org-scoped status counts this org's.
        "sessions": _count(status.get("sessions")),
        "tools": sum(_count(s.get("tool_count")) for s in own),
        "resources": len(resources),
        "prompts": len(prompts),
        "servers": own,
    }


def org_tools(organization: "Organization | None") -> list[dict[str, Any]]:
    """The org's tools. Raises ``MCPDisabled`` or ``GatewayClientError``.

    ``org_resources`` and ``org_prompts`` answer and raise the same way; an org
    with no MCP server gets an empty list without a gateway call, and so does
    every org after a status that is not org-scoped (no list is read).
    """
    return _org_items(gateway_mcp.list_tools, organization)


def org_served_tools(
    organization: "Organization | None",
    vs: str = "",
    key_id: str = "",
    server_id: str = "",
) -> list[dict[str, Any]]:
    """Preview the current org's runtime list. Never accept an org from query data.

    The gateway resolves virtual-server and key IDs within this org and applies
    the actual runtime policy. Do not reconstruct it from the saved config or
    silently fall back to the unfiltered administrative inventory.
    """
    if organization is None:
        raise GatewayClientError("Organization not found", 404, "org_not_found")
    return list(
        _gateway_read(
            lambda oid: gateway_mcp.list_served_tools(oid, vs, key_id, server_id),
            str(organization.id),
        )
    )


def org_resources(organization: "Organization | None") -> list[dict[str, Any]]:
    return _org_items(gateway_mcp.list_resources, organization)


def org_prompts(organization: "Organization | None") -> list[dict[str, Any]]:
    return _org_items(gateway_mcp.list_prompts, organization)


def run_tool_test(
    organization: "Organization | None", name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Run one of the org's tools through the gateway's admin playground.

    A tool of a server added from the connector catalog runs through the
    connector's own virtual server, so its approvals and denied tools apply;
    the gateway checks that the virtual server is the org's and has the
    tool's server. Any other tool names no virtual server.

    Raises ``NoMCPServers`` (also when the gateway's status is not
    org-scoped), ``MCPToolNotFound``, ``MCPDisabled`` or ``GatewayClientError``.
    """
    servers = org_server_ids(organization)
    if organization is None or not servers:
        raise NoMCPServers(NO_MCP_SERVERS_MESSAGE)
    org_id = str(organization.id)
    if not _is_org_scoped(org_id):
        raise NoMCPServers(NO_MCP_SERVERS_MESSAGE)
    # The tool's server is the one the gateway's tool list names. A name prefix
    # cannot tell, because a server id may contain the "_" separator.
    tools = _gateway_read(gateway_mcp.list_tools, org_id)
    owner = next((t["server_id"] for t in tools if t.get("name") == name), None)
    if owner not in servers:
        raise MCPToolNotFound(MCP_TOOL_NOT_FOUND_MESSAGE)
    vs = _connector_virtual_server(organization, owner)
    return dict(
        _gateway_read(
            lambda oid: gateway_mcp.run_tool_test(oid, name, arguments, vs), org_id
        )
    )


def _disabled_status() -> dict[str, Any]:
    return {
        "enabled": False,
        "sessions": 0,
        "tools": 0,
        "resources": 0,
        "prompts": 0,
        "servers": [],
    }


def _org_items(
    fetch: Callable[[str], list[dict[str, Any]]], organization: "Organization | None"
) -> list[dict[str, Any]]:
    servers = org_server_ids(organization)
    if organization is None or not servers:
        return []
    org_id = str(organization.id)
    if not _is_org_scoped(org_id):
        return []
    items = _gateway_read(fetch, org_id)
    return _own(items, servers)


def _is_org_scoped(org_id: str) -> bool:
    """Whether the gateway answers MCP from this org's own pool, not from a
    registry shared by every org. Raises ``MCPDisabled`` or
    ``GatewayClientError``."""
    status = _gateway_read(gateway_mcp.get_status, org_id)
    return gateway_mcp.is_org_scoped_status(status)


def _counted_items(
    fetch: Callable[[str], list[dict[str, Any]]],
    org_id: str,
    servers: frozenset[str],
) -> list[dict[str, Any]]:
    """The org's items for a status count: none when the read fails.

    The status call is the one that reports an outage.
    """
    try:
        items = fetch(org_id)
    except GatewayClientError as e:
        logger.warning(
            "mcp_list_unavailable", org_id=org_id, fetch=fetch.__name__, error=str(e)
        )
        return []
    return _own(items, servers)


def _gateway_read(fetch: Callable[[str], Any], org_id: str) -> Any:
    """``fetch(org_id)``, raising ``MCPDisabled`` when the gateway's MCP is off."""
    try:
        return fetch(org_id)
    except GatewayClientError as e:
        if _is_mcp_off(e):
            raise MCPDisabled(GATEWAY_MCP_DISABLED_MESSAGE) from e
        raise


def _is_mcp_off(error: GatewayClientError) -> bool:
    # With MCP off the router returns not_found. Preserve legacy untyped 404
    # handling, but never confuse a known org or virtual-server miss with it.
    return error.status_code == 404 and error.error_code in (None, "not_found")


def _own(items: list[dict[str, Any]], servers: frozenset[str]) -> list[dict[str, Any]]:
    return [item for item in items if item["server_id"] in servers]


def _count(value: Any) -> int:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else 0
    )
