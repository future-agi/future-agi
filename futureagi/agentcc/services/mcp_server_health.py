"""Whether an organization's MCP servers work, as the gateway reports it."""

from typing import Any

import structlog

from agentcc.services.gateway_admin import mcp as gateway_mcp_admin
from agentcc.services.gateway_client import GatewayClientError

logger = structlog.get_logger(__name__)

_TOTALS = ("tools", "resources", "prompts")
_REPORTED = ("tool_count", "last_error", "last_refreshed_at", "era", "transport")


def reported_health(live: dict[str, Any], server_config: dict[str, Any]) -> bool | None:
    """True, False, or None when the gateway cannot tell yet.

    ``healthy`` is also false for a server that the gateway has not called: one
    that waits for a person's own credential, or one that was just saved. That
    is no failure. An error is, and so is a shared connection that was read
    before and is gone.
    """
    if live.get("healthy") is True:
        return True
    if str(live.get("last_error") or "").strip():
        return False
    credential = server_config.get("credential")
    mode = server_config.get("credential_mode") or (
        credential.get("mode") if isinstance(credential, dict) else None
    )
    shared = str(mode or "none").strip().lower() in ("none", "shared")
    if live.get("healthy") is False and live.get("last_refreshed_at") and shared:
        return False
    return None


def server_status(org_id: str, servers: dict[str, Any]) -> dict[str, Any]:
    """``servers`` and the totals of an MCP status answer, or {} without a gateway.

    A server that the gateway does not list, or cannot judge yet, stays only
    "configured".
    """
    try:
        status = gateway_mcp_admin.get_status(org_id)
    except GatewayClientError as exc:
        logger.warning(
            "mcp_status_gateway_unavailable",
            org_id=org_id,
            status_code=exc.status_code,
            error_code=exc.error_code,
        )
        return {}
    listed: Any = status["servers"]
    by_id = {row.get("server_id"): row for row in listed}
    rows = []
    for server_id, config in servers.items():
        row: dict[str, Any] = {"id": server_id, "status": "configured"}
        live = by_id.get(server_id)
        if live is not None:
            health = reported_health(live, config if isinstance(config, dict) else {})
            if health is not None:
                row["healthy"] = health
            row |= {name: live[name] for name in _REPORTED if live.get(name)}
            if health is not None:
                row.setdefault("tool_count", 0)
        rows.append(row)
    totals = {name: status.get(name) for name in _TOTALS}
    return {
        "servers": rows,
        **{name: total for name, total in totals.items() if isinstance(total, int)},
    }
