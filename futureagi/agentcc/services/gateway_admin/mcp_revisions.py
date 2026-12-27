"""Gateway admin calls for MCP tool revisions and server tool inventory."""

from typing import cast

import httpx
from pydantic import ValidationError

from agentcc.contracts.gateway_admin import MCPRevision
from agentcc.services import gateway_client
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

REVISIONS_PATH = "/-/mcp/revisions"
TOOLS_PATH = "/-/mcp/tools"


def _call(
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
) -> object:
    client = GatewayClient(
        base_url=gateway_client.AGENTCC_GATEWAY_INTERNAL_URL,
        admin_token=gateway_client.AGENTCC_ADMIN_TOKEN,
        admin_base_url=gateway_client.AGENTCC_ADMIN_URL or None,
    )
    try:
        return client._request(method, path, params=params)
    except httpx.HTTPError as exc:
        raise GatewayClientError(f"{path} transport error: {exc}") from exc
    except ValueError as exc:
        raise GatewayClientError(f"{path} returned a body that is not JSON") from exc


def list_revisions(org_id: str) -> list[dict[str, object]]:
    """Return the org's held tool revisions, each validated against ``MCPRevision``.

    Raises ``GatewayClientError`` with the HTTP status for 4xx/5xx responses,
    or without a status for transport failures or malformed payloads.
    """
    body = _call("GET", REVISIONS_PATH, params={"org_id": org_id})
    items = body.get("revisions") if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise GatewayClientError(f"{REVISIONS_PATH} returned no revisions list")
    out: list[dict[str, object]] = []
    for item in items:
        try:
            MCPRevision.model_validate(item)
        except ValidationError as exc:
            raise GatewayClientError(
                f"{REVISIONS_PATH} returned a record that is not mcp-revision-v1: "
                f"{exc.error_count()} errors"
            ) from None
        if not isinstance(item, dict) or item.get("org_id") != org_id:
            raise GatewayClientError(
                f"{REVISIONS_PATH} returned a record of another org"
            )
        out.append(cast("dict[str, object]", item))
    return out


def list_tools(org_id: str) -> list[dict[str, object]]:
    """Return the gateway's current MCP tool inventory for ``org_id``.

    Normalizes both ``{"tools": [...]}`` (v1) and bare list responses, setting
    ``server_id`` on each item from ``server_id`` or legacy ``server``.
    """
    body = _call("GET", TOOLS_PATH, params={"org_id": org_id})
    raw: object = body.get("tools") if isinstance(body, dict) else body
    if not isinstance(raw, list):
        raise GatewayClientError(f"{TOOLS_PATH} returned no tools list")
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        server = item.get("server_id") or item.get("server")
        out.append({**item, "server_id": server if isinstance(server, str) else None})
    return out
