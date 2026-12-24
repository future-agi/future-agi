"""Whether an organization's MCP servers work, as the gateway reports it."""

import re
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import structlog

from agentcc.services.gateway_admin import mcp as gateway_mcp_admin
from agentcc.services.gateway_client import GatewayClientError

logger = structlog.get_logger(__name__)

_TOTALS = ("tools", "resources", "prompts")
_REPORTED = ("tool_count", "last_refreshed_at", "era", "transport")

# An address in an error text, also with its slashes escaped as in JSON.
_ADDRESS = re.compile(
    r"([a-z][a-z0-9+.-]*):(?:\\*(?:/|u002f)){2}([^\s\"'<>]+)", re.IGNORECASE
)
_HIDDEN = "…"

# In seconds. The page waits 15 for its answer, and the settings are read first.
_STATUS_TIMEOUT = 4.0


def shown_error(text: str, address: object) -> str:
    """An error of a server for every member to read.

    A server can have its key in the path, the query or the user part of its
    address, under any name. So an address keeps its scheme and host only, and
    what the text repeats of the server's own ``address`` goes, wherever it
    stands. The gateway does the same; an older one does not.
    """

    def scheme_and_host(found: re.Match) -> str:
        address = found[2].rstrip(":.,;)]")
        host, *rest = re.split(r"[/\\?#]", address, maxsplit=1)
        # With an "@" behind the first slash, where the user part ends is not
        # certain.
        shown = _HIDDEN if "@" in "".join(rest) else host.rpartition("@")[2]
        return f"{found[1]}://{shown}{found[2][len(address) :]}"

    text = _ADDRESS.sub(scheme_and_host, text)
    for part in _address_parts(address):
        text = text.replace(part, _HIDDEN)
    return text


def _address_parts(address: object) -> list[str]:
    """The parts of ``address`` that can be a key, the longest first."""
    if not isinstance(address, str):
        return []
    try:
        url = urlsplit(address)
    except ValueError:
        return []
    long = [*url.path.split("/"), url.fragment]
    user = url.netloc.rpartition("@")[0]
    short = [user, *user.split(":", 1)]
    short += [pair.partition("=")[2] for pair in re.split("[&;]", url.query)]
    short += [value for _, value in parse_qsl(url.query)]
    parts = {p for raw in long for p in (raw, unquote(raw)) if len(p) >= 8}
    parts |= {p for raw in short for p in (raw, unquote(raw)) if len(p) >= 4}
    return sorted(parts, key=len, reverse=True)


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
    # Only a person's own connection ends with their session.
    shared = str(mode or "none").strip().lower() != "per_user"
    if live.get("healthy") is False and live.get("last_refreshed_at") and shared:
        return False
    return None


def server_status(org_id: str, servers: dict[str, Any]) -> dict[str, Any]:
    """``servers`` and the totals of an MCP status answer, or {} without a gateway.

    A server that the gateway does not list, or cannot judge yet, stays only
    "configured".
    """
    try:
        status = gateway_mcp_admin.get_status(org_id, timeout=_STATUS_TIMEOUT)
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
            config = config if isinstance(config, dict) else {}
            health = reported_health(live, config)
            if health is not None:
                row["healthy"] = health
            row |= {name: live[name] for name in _REPORTED if live.get(name)}
            if error := str(live.get("last_error") or "").strip():
                row["last_error"] = shown_error(error, config.get("url"))
            if health is not None:
                row.setdefault("tool_count", 0)
        rows.append(row)
    totals = {name: status.get(name) for name in _TOTALS}
    return {
        "servers": rows,
        **{name: total for name, total in totals.items() if isinstance(total, int)},
    }
