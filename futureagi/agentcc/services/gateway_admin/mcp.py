"""Gateway admin calls for MCP, with org-scoped response validation."""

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


def get_status(org_id: str) -> dict[str, object]:
    """Return the gateway's MCP status body for ``org_id``."""
    body = _get(STATUS_PATH, org_id)
    if not isinstance(body, dict):
        raise GatewayClientError(f"{STATUS_PATH} returned a {type(body).__name__}")
    servers = body.get("servers") or []
    if not isinstance(servers, list):
        raise GatewayClientError(f"{STATUS_PATH} servers is not a list")
    return {**body, "servers": [s for s in servers if isinstance(s, dict)]}


def is_org_scoped_status(status: dict[str, object]) -> bool:
    """Return True when the status payload reports org-scoped MCP state."""
    return "org_enabled" in status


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
) -> object:
    client = GatewayClient(
        base_url=gateway_client.AGENTCC_GATEWAY_INTERNAL_URL,
        admin_token=gateway_client.AGENTCC_ADMIN_TOKEN,
        admin_base_url=gateway_client.AGENTCC_ADMIN_URL or None,
    )
    try:
        return client._request(method, path, params=params, json_body=json)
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
