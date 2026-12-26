"""Gateway admin calls for MCP, with org-scoped response validation."""

import re
from typing import cast

import httpx
from pydantic import ValidationError

from agentcc.contracts.gateway_admin import MCPAdminTools
from agentcc.services import gateway_client
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

STATUS_PATH = "/-/mcp/status"
TOOLS_PATH = "/-/mcp/tools"
RESOURCES_PATH = "/-/mcp/resources"
PROMPTS_PATH = "/-/mcp/prompts"
TEST_PATH = "/-/mcp/test"


def get_status(org_id: str, timeout: float | None = None) -> dict[str, object]:
    """Return the gateway's MCP status body for ``org_id``."""
    body = _call("GET", STATUS_PATH, params={"org_id": org_id}, timeout=timeout)
    if not isinstance(body, dict):
        raise GatewayClientError(f"{STATUS_PATH} returned a {type(body).__name__}")
    servers = body.get("servers") or []
    if not isinstance(servers, list):
        raise GatewayClientError(f"{STATUS_PATH} servers is not a list")
    return {**body, "servers": [s for s in servers if isinstance(s, dict)]}


def is_org_scoped_status(status: dict[str, object]) -> bool:
    """Return True when the status payload reports org-scoped MCP state."""
    return "org_enabled" in status


# Credential modes in which each person or end user signs in on their own.
_PER_PERSON_MODES = ("per_user", "vendor_end_user")


def live_counts(org_id: str, servers: dict[str, object]) -> dict[str, object]:
    """The gateway's health and counts of the org's saved ``servers``.

    ``{servers, tools, resources, prompts}`` in the shape mcp-status answers,
    or {} when the gateway gives no answer for this organization. A server the
    gateway does not list (one that is off) stays "configured", with no tool.
    """
    try:
        # mcp-status reads the gateway's config first (10 s at most) and the
        # console waits 15 s for both.
        status = get_status(org_id, timeout=4.0)
    except GatewayClientError:
        return {}
    if not is_org_scoped_status(status):
        return {}
    live = {_server_id(row): row for row in cast("list[dict]", status["servers"])}
    rows = [_live_row(sid, saved, live.get(sid)) for sid, saved in servers.items()]
    counts = [row.get("tool_count") for row in rows]
    return {
        "servers": rows,
        # The gateway's own total also counts managed servers, which no list
        # in the console shows.
        "tools": sum(count for count in counts if isinstance(count, int)),
        "resources": status.get("resources") or 0,
        "prompts": status.get("prompts") or 0,
    }


def _live_row(
    server_id: str, saved: object, live: dict[str, object] | None
) -> dict[str, object]:
    row = {"id": server_id, "status": "configured", **(live or {"tool_count": 0})}
    if isinstance(error := row.get("last_error"), str):
        row["last_error"] = _ADDRESS.sub(_scheme_and_host, error)
    credential = saved.get("credential") if isinstance(saved, dict) else None
    mode = credential.get("mode") if isinstance(credential, dict) else None
    if row.get("healthy") is False and not row.get("last_error"):
        # Not connected is a failure only for a server that was connected
        # before: one never refreshed is not known yet, and one where each
        # person signs in is idle between calls (views/connector_catalog reads
        # it the same way).
        if not row.get("last_refreshed_at") or mode in _PER_PERSON_MODES:
            del row["healthy"]
    if live and mode == "per_user" and not row.get("tool_count"):
        # The gateway keeps the tools behind a person's own sign-in out of its
        # status (tenancy/personal_catalog.go): 0 means not known, not none.
        row.pop("tool_count", None)
    return row


# An address in an error, also with its slashes escaped as in JSON. It is looked
# for only from the start of a word, so a text of any length is read once.
_ADDRESS = re.compile(
    r"(?<![a-z0-9+.-])([a-z0-9+.-]+):(?:\\*(?:/|u002f)){2}([^\s\"'<>]+)",
    re.IGNORECASE,
)


def _scheme_and_host(found: re.Match[str]) -> str:
    """An address of an error, for every member to read: its scheme and host.

    The path, the query and the user part can hold a server's key.
    """
    address = found[2].rstrip(":.,;)]")
    host, *rest = re.split(r"[/\\?#]", address, maxsplit=1)
    # With an "@" behind the first slash, where the user part ends is not certain.
    shown = "…" if "@" in "".join(rest) else host.rpartition("@")[2]
    return f"{found[1]}://{shown}{found[2][len(address) :]}"


def list_tools(org_id: str) -> list[dict[str, object]]:
    """Return the gateway's MCP tool inventory for ``org_id``."""
    return _list(TOOLS_PATH, org_id, "tools")


def list_served_tools(
    org_id: str, vs: str = "", key_id: str = "", server_id: str = ""
) -> list[dict[str, object]]:
    """Return the typed runtime served-tools list for ``org_id``."""
    body = _call(
        "GET",
        "/-/mcp/served-tools",
        params={"org_id": org_id, "vs": vs, "key_id": key_id, "server_id": server_id},
    )
    try:
        result = MCPAdminTools.model_validate(body)
    except ValidationError:
        raise GatewayClientError("Invalid served-tool response") from None
    if any(tool.identity is None or tool.quarantined for tool in result.tools):
        raise GatewayClientError("Invalid served-tool identity or posture")
    return [
        tool.model_dump(
            include={
                "name",
                "server_id",
                "upstream_name",
                "revision",
                "quarantined",
                "identity",
            },
            exclude_none=True,
        )
        for tool in result.tools
    ]


def list_resources(org_id: str) -> list[dict[str, object]]:
    """Return the gateway's MCP resources for ``org_id``."""
    return _list(RESOURCES_PATH, org_id, "resources")


def list_prompts(org_id: str) -> list[dict[str, object]]:
    """Return the gateway's MCP prompts for ``org_id``."""
    return _list(PROMPTS_PATH, org_id, "prompts")


def run_tool_test(
    org_id: str, name: str, arguments: dict[str, object], vs: str = ""
) -> dict[str, object]:
    """Execute one MCP tool test through the gateway admin playground."""
    request: dict[str, object] = {
        "org_id": org_id,
        "name": name,
        "arguments": arguments,
    }
    if vs:
        request["vs"] = vs
    body = _call("POST", TEST_PATH, json=request)
    if not isinstance(body, dict):
        raise GatewayClientError(f"{TEST_PATH} returned a {type(body).__name__}")
    return cast("dict[str, object]", body)


def _get(path: str, org_id: str) -> object:
    return _call("GET", path, params={"org_id": org_id})


def _call(
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json: dict[str, object] | None = None,
    timeout: float | None = None,
) -> object:
    client = GatewayClient(
        base_url=gateway_client.AGENTCC_GATEWAY_INTERNAL_URL,
        admin_token=gateway_client.AGENTCC_ADMIN_TOKEN,
        admin_base_url=gateway_client.AGENTCC_ADMIN_URL or None,
    )
    limit = {} if timeout is None else {"timeout": timeout}
    try:
        return client._request(method, path, params=params, json_body=json, **limit)
    except httpx.HTTPError as exc:
        raise GatewayClientError(f"{path} transport error: {exc}") from exc
    except ValueError as exc:
        raise GatewayClientError(f"{path} returned a body that is not JSON") from exc


def _list(path: str, org_id: str, key: str) -> list[dict[str, object]]:
    body = _get(path, org_id)
    items = body.get(key) if isinstance(body, dict) else body
    if not isinstance(items, list):
        raise GatewayClientError(f"{path} returned no {key} list")
    return [
        {**item, "server_id": _server_id(item)}
        for item in items
        if isinstance(item, dict)
    ]


def _server_id(item: dict[str, object]) -> str | None:
    value = item.get("server_id")
    return value if isinstance(value, str) and value else None
