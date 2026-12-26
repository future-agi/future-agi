"""MCP admin reads and the tool playground, for one org (plan section 5, M6).

Every answer is about the org's own servers, the ``mcp.servers`` of its active
config. Until M9 the gateway keeps one registry for every org, so anything it
returns that is not attributed to one of those servers is left out. Such a
gateway builds that registry from its own config file, never from an org's
servers, so a status that is not org-scoped (no ``org_enabled``) counts as no
org servers: the status reads as disabled with ``reason``
``gateway_not_org_scoped``, every list is empty, and the playground refuses
the run.

A gateway that runs with MCP off registers no ``/-/mcp/*`` route and answers
404. The status then reads as disabled with ``reason`` ``gateway_mcp_disabled``
for every org, and a list read raises ``MCPDisabled``. Any other gateway
failure stays an error: ``gateway_unreachable`` on the status,
``GatewayClientError`` from a list read. The playground answers each of them
with ``ToolRunRefused``.
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx
import structlog

from accounts.models.audit_log import AuditAction, AuditScope
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.gateway_admin import mcp as gateway_mcp
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from tfc.utils.audit import log_audit

if TYPE_CHECKING:
    from accounts.models import Organization, User

logger = structlog.get_logger(__name__)

MCP_TOOL_NOT_FOUND = "mcp_tool_not_found"
MCP_TOOL_NOT_FOUND_MESSAGE = (
    "The gateway doesn't list this tool for your organization. Choose another tool."
)
MCP_TOOL_AMBIGUOUS = "mcp_tool_ambiguous"
MCP_TOOL_AMBIGUOUS_MESSAGE = (
    "More than one tool of your organization has this name, so the gateway can't "
    "tell which one to run. Rename one of the MCP servers, then try again."
)
# The same code: both tools are of one server, so no other name of the server helps.
_TWO_TOOLS_ALIKE = (
    "The gateway doesn't tell capitals apart, and reads every sign but letters, digits, "
    "'_', '.' and '-' as '_'. The server has to give one of them another name."
)
MCP_TOOL_TWICE_MESSAGE = (
    "This MCP server has more than one tool of this name for the gateway, so none of "
    "them ran. " + _TWO_TOOLS_ALIKE
)
MCP_OFF_FOR_ORG = "mcp_off_for_organization"
MCP_OFF_FOR_ORG_MESSAGE = (
    "MCP is off for your organization, or it has no MCP servers. Turn MCP on and "
    "add a server, then try again."
)
MCP_CONNECTOR_RULES_MISSING = "mcp_connector_rules_missing"
MCP_CONNECTOR_RULES_MISSING_MESSAGE = (
    "This connector's virtual server is missing, so its approvals and access rules "
    "can't be applied. The tool did not run. Remove the connector and add it again."
)
# The same gap for a resource or a prompt that a person opens in the console.
MCP_ITEM_CONNECTOR_RULES_MISSING_MESSAGE = (
    "This connector's virtual server is missing, so its access rules can't be applied. "
    "Remove the connector and add it again."
)
MCP_RUN_NOT_RECORDED = "mcp_run_not_recorded"
MCP_RUN_NOT_RECORDED_MESSAGE = (
    "This run couldn't be written to the audit log, so the tool did not run. "
    "Try again in a moment."
)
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
# The same refusal for a resource or a prompt that a person opens in the console.
MCP_ITEM_ACCESS_DEFAULT_DENY_MESSAGE = (
    "This was refused: the organization's MCP access default (access.default) is Deny. "
    "An Owner or Admin can change it to Allow in Gateway > Settings > Deny rules, or set a "
    "virtual server that has this server as the organization default in Gateway > MCP > "
    "Virtual servers."
)
# A listed resource or prompt that the virtual server leaves out, the organization's
# default or a connector's own: the gateway names the setting where it names the rule
# of a refusal.
MCP_ITEM_NOT_SERVED = "mcp_item_not_served"
_DEFAULT_VIRTUAL_SERVER = "Your organization's default virtual server"
_CONNECTOR_VIRTUAL_SERVER = "This connector's own virtual server"
_ITEM_NOT_SERVED_MESSAGES = {
    "virtual_server.members": (
        "{where} doesn't have this server, so what the server lists isn't served. An "
        "Owner or Admin can add it in Gateway > MCP > Virtual servers."
    ),
    "virtual_server.account_label": (
        "{where} has this server under an account label that the gateway can't use, so "
        "what the server lists isn't served. A label has no '__' in it and no '_' at "
        "its ends."
    ),
    "virtual_server.naming": (
        "{where} has flat names, and this name is already in use there, so this one "
        "isn't served. An Owner or Admin can change Tool names to Prefixed in Gateway > "
        "MCP > Virtual servers."
    ),
    "virtual_server.same_name": (
        "Another prompt of this server has the same name for the gateway, so this one "
        "isn't served. The gateway doesn't tell capitals apart, and reads every sign "
        "but letters, digits, '_', '.' and '-' as '_'. The server has to give one of "
        "them another name."
    ),
}
# Try a tool on a listed tool that its virtual server, the organization's default or a
# connector's own, does not serve by the name of the list. The tool did not run.
MCP_TOOL_NOT_SERVED = "mcp_tool_not_served"
# The page of a virtual server has no field for an override of one tool.
_SET_BY_API = (
    "The Console can't change that: it was set through the API, as {field} in the "
    "virtual server's overrides."
)
_TOOL_NOT_SERVED_MESSAGES = {
    "virtual_server.members": (
        "{where} doesn't have this tool's server, so the tool did not run. An Owner or "
        "Admin can add the server in Gateway > MCP > Virtual servers."
    ),
    "virtual_server.tools": (
        "{where} leaves this tool out, so it did not run. An Owner or Admin can change "
        "its tools in Gateway > MCP > Virtual servers."
    ),
    "virtual_server.hidden": (
        "{where} hides this tool, so it did not run. "
        + _SET_BY_API.format(field="hidden")
    ),
    "virtual_server.own_name": (
        "{where} gives this tool another name, which Try a tool can't use, so it did not "
        "run. MCP clients see that name. " + _SET_BY_API.format(field="name")
    ),
    "virtual_server.name_taken": (
        "{where} gives this tool a name that another tool has, or that the gateway keeps "
        "for itself, so it isn't served and did not run. "
        + _SET_BY_API.format(field="name")
    ),
    "virtual_server.name_given": (
        "{where} gives this tool's name to another tool, so this one isn't served and did "
        "not run. " + _SET_BY_API.format(field="name")
    ),
    "virtual_server.flat_names": (
        "{where} has flat names, so this tool has another name there, which Try a tool "
        "can't use, and it did not run. It can run here once Tool names is set to "
        "Prefixed in Gateway > MCP > Virtual servers. MCP clients then see other names, "
        "too."
    ),
    "virtual_server.account": (
        "{where} has this tool's server only under an account, so the tool has another "
        "name there, which Try a tool can't use, and it did not run. An Owner or Admin "
        "can add the server itself in Gateway > MCP > Virtual servers."
    ),
    "virtual_server.account_label": (
        "{where} has this tool's server under an account label that the gateway can't "
        "use, so the tool did not run. A label has no '__' in it and no '_' at its ends."
    ),
    "virtual_server.naming": (
        "{where} has flat names, and another tool has this name there, so this one isn't "
        "served and did not run. An Owner or Admin can change Tool names to Prefixed in "
        "Gateway > MCP > Virtual servers."
    ),
    "virtual_server.same_name": (
        "Another tool has the same name for the gateway, so this one isn't served and did "
        "not run. " + _TWO_TOOLS_ALIKE
    ),
    "tool_revisions": (
        "This tool is held for review: no admin has accepted it as it is now. It did not "
        "run. An Owner or Admin can accept it in Connectors & MCP > Security & approvals "
        "> Tool trust."
    ),
}
# For a reason that this version does not know, from a gateway of another version.
# "virtual_server.renamed" is one: some gateways said it for three causes.
_TOOL_NOT_SERVED_MESSAGE = (
    "{where} doesn't serve this tool under this name, so it did not run."
)
# Try a tool on a tool its virtual server holds for an approval (the gateway's
# approval_required): the admin's call asks for no approval, so the tool did
# not run and nothing waits under MCP > Approvals for it.
MCP_APPROVAL_REQUIRED = "mcp_approval_required"
MCP_APPROVAL_REQUIRED_MESSAGE = (
    "This tool needs an approval before it runs, so Try a tool cannot run it. "
    "Agents' calls to it wait for an approval under MCP > Approvals."
)
MCP_ACCESS_DENIED = "mcp_access_denied"
MCP_CALL_BLOCKED = "mcp_call_blocked"
MCP_CALL_BLOCKED_MESSAGE = "A guardrail blocked this call. The tool did not run."
MCP_RUN_REFUSED = "mcp_run_refused"
MCP_RUN_REFUSED_MESSAGE = "The gateway refused this call. The tool did not run."
# The two answers after which the tool ran, or may have.
MCP_RUN_UNCONFIRMED = "mcp_run_unconfirmed"
MCP_RUN_UNCONFIRMED_MESSAGE = "The tool may still have run. Check before you try again."
MCP_RESULT_WITHHELD = "mcp_result_withheld"
MCP_RESULT_WITHHELD_MESSAGE = "The tool ran, but the gateway withheld its result."
GATEWAY_MCP_DISABLED = "gateway_mcp_disabled"
GATEWAY_MCP_DISABLED_MESSAGE = "MCP is turned off for this deployment."
GATEWAY_NOT_ORG_SCOPED = "gateway_not_org_scoped"
GATEWAY_NOT_ORG_SCOPED_MESSAGE = (
    "This gateway version can't run a tool for one organization. Update the "
    "gateway to use Try a tool."
)
GATEWAY_UNREACHABLE = "gateway_unreachable"
GATEWAY_UNREACHABLE_MESSAGE = "The gateway could not be reached for MCP data."
RUN_NOT_SENT_MESSAGE = (
    "The gateway didn't confirm that it can run your organization's tools, so the "
    "tool did not run. Try again in a moment."
)

# Shorter than the gateway's own default for one call: a person waits for the answer
# here. A tool that needs longer may still have run (MCP_RUN_UNCONFIRMED_MESSAGE).
TOOL_RUN_TIMEOUT = 45.0
# The failures of a request that never left: nothing ran.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# The gateway's codes for a call that it sent to the MCP server and that failed
# there. ``upstream_error`` is every such failure, a timeout included. A server
# that limits calls has answered, so whether the tool ran is not known.
_SENT_AND_FAILED = frozenset({"upstream_error", "upstream_rate_limited"})
# The gateway's own 503s, given before any call: nothing ran. Any other 5xx can
# come from a proxy that lost the answer.
_NOT_RUN_5XX = frozenset({"policy_unavailable", "mcp_tenancy_unavailable"})


class ToolRunRefused(Exception):
    """The tool did not run. ``code`` and ``message`` are for the caller and are
    held here: never the gateway's or the upstream's text."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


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


def _from_catalog(server: Any) -> bool:
    from agentcc.contracts.gateway_admin import MCPServerOrgConfig
    from agentcc.services.config_push import field_input_names

    keys = field_input_names(MCPServerOrgConfig, "catalog_ref")
    return isinstance(server, dict) and any(server.get(key) for key in keys)


def _connector_virtual_server(mcp: dict[str, Any], server_id: str) -> str | None:
    """The id of the virtual server the connector catalog wrote for the
    catalog server ``server_id``: the one under the server's own id that has
    it as a member, as the catalog's read finds it. None for a server the
    organization added itself. A connector whose own virtual server is gone is
    refused: without it, its approvals and denied tools would not apply."""
    servers = mcp.get("servers")
    if not isinstance(servers, dict) or not _from_catalog(servers.get(server_id)):
        return None
    virtual_servers = mcp.get("virtual_servers")
    own = virtual_servers.get(server_id) if isinstance(virtual_servers, dict) else None
    members = own.get("members") if isinstance(own, dict) else None
    vs_id = own.get("id") if isinstance(own, dict) else None
    if (
        not isinstance(members, list)
        or server_id not in members
        or not isinstance(vs_id, str)
        or not vs_id
    ):
        raise ToolRunRefused(
            409, MCP_CONNECTOR_RULES_MISSING, MCP_CONNECTOR_RULES_MISSING_MESSAGE
        )
    return vs_id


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


def item_virtual_server(
    organization: "Organization",
    fetch: Callable[[str], list[dict[str, Any]]],
    field: str,
    wanted: str,
) -> str | None:
    """The virtual server through which a person opens a listed resource or prompt,
    as for Try a tool: the connector's own for an item of a server added from the
    connector catalog, None for any other, which the organization's default serves.

    ``fetch`` lists the items (``gateway_mcp.list_resources`` or ``list_prompts``) and
    ``wanted`` is an item's ``ref`` or its own ``field``; an item that is not listed is
    the gateway's to answer. Raises ``ToolRunRefused`` for a connector whose virtual
    server is gone, and ``GatewayClientError``.
    """
    mcp = _active_mcp(organization)
    servers = mcp.get("servers")
    if not isinstance(servers, dict) or not any(map(_from_catalog, servers.values())):
        return None
    items = _own(fetch(str(organization.id)), frozenset(servers))
    for key in ("ref", field):
        for item in items:
            if item.get(key) != wanted:
                continue
            try:
                return _connector_virtual_server(mcp, item["server_id"])
            except ToolRunRefused as e:
                raise ToolRunRefused(
                    e.status_code, e.code, MCP_ITEM_CONNECTOR_RULES_MISSING_MESSAGE
                ) from e
    return None


def run_tool_test(
    organization: "Organization", actor: "User", name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Run one of the org's tools once, as the org's admin on the gateway.

    Raises ``ToolRunRefused`` when nothing ran. A returned result means that
    the tool ran, or may have: its ``code`` is then ``mcp_result_withheld`` or
    ``mcp_run_unconfirmed``. The call is sent once and never again.

    A tool of a server added from the connector catalog runs through the
    connector's own virtual server, so its approvals and denied tools apply;
    the gateway checks that the virtual server is the org's and has the
    tool's server. Any other tool names no virtual server.
    """
    mcp = _active_mcp(organization)
    servers = mcp.get("servers")
    if mcp.get("enabled") is not True or not isinstance(servers, dict) or not servers:
        raise ToolRunRefused(400, MCP_OFF_FOR_ORG, MCP_OFF_FOR_ORG_MESSAGE)
    org_id = str(organization.id)
    server_id = _tool_server(org_id, name, servers)
    vs = _connector_virtual_server(mcp, server_id)
    # Before the call, so that a run whose answer is lost is recorded too. The
    # gateway knows the caller only as the org's admin: with no entry, no run.
    entry = log_audit(
        organization=organization,
        actor=actor,
        action=AuditAction.MCP_TOOL_RUN_STARTED,
        scope=AuditScope.ORGANIZATION,
        target_id=organization.id,
        metadata={"server_id": server_id, "tool": name},
    )
    if entry is None:
        raise ToolRunRefused(503, MCP_RUN_NOT_RECORDED, MCP_RUN_NOT_RECORDED_MESSAGE)
    try:
        result = get_gateway_client().mcp_call_tool(
            org_id=org_id,
            name=name,
            arguments=arguments,
            vs=vs,
            timeout=TOOL_RUN_TIMEOUT,
            test_run=True,
        )
    except GatewayClientError as e:
        logger.warning(
            "mcp_tool_run_failed",
            org_id=org_id,
            status_code=e.status_code,
            error_code=e.error_code,
        )
        if isinstance(e.__cause__, _NOT_SENT):
            raise ToolRunRefused(503, GATEWAY_UNREACHABLE, RUN_NOT_SENT_MESSAGE) from e
        if e.error_code in _NOT_RUN_5XX or (e.status_code and e.status_code < 500):
            raise ToolRunRefused(409, MCP_RUN_REFUSED, MCP_RUN_REFUSED_MESSAGE) from e
        return _unconfirmed_run()
    except (httpx.HTTPError, ValueError) as e:
        # The connection broke, or the answer was no JSON.
        logger.warning(
            "mcp_tool_run_failed", org_id=org_id, error_type=type(e).__name__
        )
        return _unconfirmed_run()
    return _run_answer(result, vs)


def _tool_server(org_id: str, name: str, servers: dict[str, Any]) -> str:
    """The id of the org's server that has the tool ``name``, from the gateway's
    tool list. The name cannot tell: a server id may contain the separator.

    The status is read first. A gateway without org-scoped MCP serves the
    operator's own tools on the same route and ignores the org, so a run is
    sent only after a status that says it is on for this org.
    """
    try:
        status = _gateway_read(gateway_mcp.get_status, org_id)
        if not gateway_mcp.is_org_scoped_status(status):
            raise ToolRunRefused(
                400, GATEWAY_NOT_ORG_SCOPED, GATEWAY_NOT_ORG_SCOPED_MESSAGE
            )
        if status["org_enabled"] is False:
            raise ToolRunRefused(400, MCP_OFF_FOR_ORG, MCP_OFF_FOR_ORG_MESSAGE)
        if status.get("enabled") is not True or status["org_enabled"] is not True:
            raise ToolRunRefused(503, GATEWAY_UNREACHABLE, RUN_NOT_SENT_MESSAGE)
        tools = _gateway_read(gateway_mcp.list_tools, org_id)
    except MCPDisabled as e:
        raise ToolRunRefused(404, GATEWAY_MCP_DISABLED, str(e)) from e
    except GatewayClientError as e:
        logger.warning(
            "mcp_tool_run_not_sent",
            org_id=org_id,
            status_code=e.status_code,
            error_code=e.error_code,
        )
        raise ToolRunRefused(503, GATEWAY_UNREACHABLE, RUN_NOT_SENT_MESSAGE) from e
    # A tool of a server that is not the org's reads as unknown, so a caller
    # learns nothing about other orgs.
    owners = [
        t["server_id"] for t in _own(tools, frozenset(servers)) if t.get("name") == name
    ]
    if not owners:
        raise ToolRunRefused(404, MCP_TOOL_NOT_FOUND, MCP_TOOL_NOT_FOUND_MESSAGE)
    if len(owners) > 1:
        one_server = len(set(owners)) == 1
        message = MCP_TOOL_TWICE_MESSAGE if one_server else MCP_TOOL_AMBIGUOUS_MESSAGE
        raise ToolRunRefused(409, MCP_TOOL_AMBIGUOUS, message)
    return str(owners[0])


def _run_answer(result: dict[str, Any], vs: str | None) -> dict[str, Any]:
    """The gateway's answer to a run (``TestToolResult``), for the caller.

    ``is_error`` with no ``code`` is the tool's own error. A ``code`` is the
    gateway's: with ``is_error`` the tool ran and its result was withheld, and
    without it nothing ran, except for ``_SENT_AND_FAILED``.
    """
    code = result.get("code")
    is_error = result.get("is_error")
    content = result.get("content", [])  # left out when the tool returned nothing
    if (
        not isinstance(code, str | None)
        or code in _SENT_AND_FAILED
        or not isinstance(is_error, bool)
        or not isinstance(content, list)
    ):
        return _unconfirmed_run()
    if code and is_error:
        return {
            "is_error": True,
            "code": MCP_RESULT_WITHHELD,
            "error": MCP_RESULT_WITHHELD_MESSAGE,
        }
    if code or (result.get("error") and not is_error):
        raise _refused_by_gateway(code, result.get("rule"), vs)
    return {
        key: value
        for key, value in {**result, "content": content}.items()
        if key
        in {
            "content",
            "is_error",
            "duration_ms",
            "guardrail_pre",
            "guardrail_post",
            "server",
        }
    }


def with_access_refusal(result: Any, vs: str | None = None) -> Any:
    """The gateway's answer to reading a resource or a prompt, with the setting
    named when an access rule or the virtual server hides an item that is there.
    ``vs`` is the virtual server that was asked, when it is a connector's own."""
    rule = result.get("rule") if isinstance(result, dict) else None
    if not rule or not isinstance(rule, str):
        return result
    if rule == "access.default":
        return {
            **result,
            "code": MCP_ACCESS_DEFAULT_DENY,
            "error": MCP_ITEM_ACCESS_DEFAULT_DENY_MESSAGE,
        }
    if rule in _ITEM_NOT_SERVED_MESSAGES:
        return {
            **result,
            "code": MCP_ITEM_NOT_SERVED,
            "error": _ITEM_NOT_SERVED_MESSAGES[rule].format(
                where=_CONNECTOR_VIRTUAL_SERVER if vs else _DEFAULT_VIRTUAL_SERVER
            ),
        }
    return {
        **result,
        "code": MCP_ACCESS_DENIED,
        "error": f"An access rule of your organization refused this ({rule}).",
    }


def _refused_by_gateway(code: str | None, rule: Any, vs: str | None) -> ToolRunRefused:
    """The refusal for a gateway answer that says that nothing ran. ``vs`` is the
    virtual server that was asked, when it is a connector's own."""
    if code == "tool_denied" and rule == "access.default":
        return ToolRunRefused(
            403, MCP_ACCESS_DEFAULT_DENY, MCP_ACCESS_DEFAULT_DENY_MESSAGE
        )
    if code == "tool_denied":
        named = f" ({rule})" if rule and isinstance(rule, str) else ""
        return ToolRunRefused(
            403,
            MCP_ACCESS_DENIED,
            f"An access rule of your organization refused this tool{named}. "
            "The tool did not run.",
        )
    if code == "approval_required":
        return ToolRunRefused(403, MCP_APPROVAL_REQUIRED, MCP_APPROVAL_REQUIRED_MESSAGE)
    if code == "tool_call_blocked":
        return ToolRunRefused(403, MCP_CALL_BLOCKED, MCP_CALL_BLOCKED_MESSAGE)
    not_served = _TOOL_NOT_SERVED_MESSAGES.get(rule) if isinstance(rule, str) else None
    if not not_served and isinstance(rule, str) and rule.startswith("virtual_server."):
        not_served = _TOOL_NOT_SERVED_MESSAGE
    if code in ("tool_not_found", "tool_quarantined") and not_served:
        where = _CONNECTOR_VIRTUAL_SERVER if vs else _DEFAULT_VIRTUAL_SERVER
        return ToolRunRefused(409, MCP_TOOL_NOT_SERVED, not_served.format(where=where))
    if code == "tool_not_found":
        return ToolRunRefused(404, MCP_TOOL_NOT_FOUND, MCP_TOOL_NOT_FOUND_MESSAGE)
    # With no code the gateway did not find the tool, or found more than one, or
    # could not read the arguments. Only its own text says which.
    if not code:
        return ToolRunRefused(409, MCP_RUN_REFUSED, MCP_RUN_REFUSED_MESSAGE)
    return ToolRunRefused(
        409,
        MCP_RUN_REFUSED,
        f"The gateway refused this call ({code}). The tool did not run.",
    )


def _unconfirmed_run() -> dict[str, Any]:
    return {
        "is_error": True,
        "code": MCP_RUN_UNCONFIRMED,
        "error": MCP_RUN_UNCONFIRMED_MESSAGE,
    }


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
