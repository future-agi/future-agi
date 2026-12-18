"""The tools on a person's own account at a sign-in (per-person) MCP server.

The gateway's organization tool list never holds these: it lists a per-person
server's tools only for a caller with the person's own account, and the
console's admin reads carry no person. So a drawer that lists them reads them
here through the gateway's connection probe (``gateway_admin.mcp_probe``),
with the person's own token (``mcp_upstream_tokens``), which the gateway uses
for that one probe and never stores or logs. Neither does this module: no token
value is logged, returned or named in an error.
"""

import re
from dataclasses import dataclass

from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens
from agentcc.services.gateway_admin import mcp_probe
from agentcc.services.gateway_client import GatewayClientError

SIGNIN_NEEDED = "signin_needed"
SIGNIN_NEEDED_MESSAGE = (
    "Your sign-in has expired or was removed, so the app's tools could not be "
    "listed. Sign in again to list them."
)
LISTING_FAILED = "connector_tool_listing_failed"
LISTING_NOT_SUPPORTED = "connector_tool_listing_not_supported"
GATEWAY_UNREACHABLE = "gateway_unreachable"
GATEWAY_MCP_DISABLED = "gateway_mcp_disabled"
_AUTH_REQUIRED = "auth_required"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TOOL_NAME = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


@dataclass(frozen=True)
class AccountTool:
    name: str
    title: str
    description: str
    read_only: bool
    destructive: bool

    def body(self) -> dict[str, str | bool]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "read_only": self.read_only,
            "destructive": self.destructive,
        }


class AccountToolsRefused(Exception):
    """Why no list was read, with a stable ``code`` and the HTTP ``status``."""

    def __init__(self, code: str, message: str, status: int):
        super().__init__(message)
        self.code = code
        self.status = status


def _parse_tool(raw: object) -> AccountTool | None:
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
        return None
    raw_title = raw.get("title")
    title = raw_title if isinstance(raw_title, str) else ""
    raw_desc = raw.get("description")
    description = raw_desc if isinstance(raw_desc, str) else ""
    read_only_hint = (
        raw.get("read_only_hint")
        if isinstance(raw.get("read_only_hint"), bool)
        else None
    )
    destructive_hint = (
        raw.get("destructive_hint")
        if isinstance(raw.get("destructive_hint"), bool)
        else None
    )
    read_only = read_only_hint is True
    destructive = (
        destructive_hint is True if read_only else destructive_hint is not False
    )
    return AccountTool(
        name=name,
        title=title,
        description=description,
        read_only=read_only,
        destructive=destructive,
    )


def _probe_account_tools(
    org_id: str, url: str, *, transport: str, bearer_token: str
) -> list[AccountTool]:
    """List tools at ``url`` through the gateway probe with a bearer token."""
    try:
        result = mcp_probe.probe(
            org_id,
            url,
            transport=transport,
            auth={"type": "bearer", "value": bearer_token},
        )
    except mcp_probe.ProbeRefused as exc:
        raise AccountToolsRefused(
            LISTING_FAILED,
            f"the gateway refused to list the provider's tools: {exc}",
            502,
        ) from None
    except GatewayClientError as exc:
        if exc.status_code == 404:
            raise AccountToolsRefused(
                GATEWAY_MCP_DISABLED,
                "MCP is turned off for this deployment, so tools cannot be listed.",
                404,
            ) from None
        raise AccountToolsRefused(
            GATEWAY_UNREACHABLE,
            "The gateway could not list the provider's tools.",
            502,
        ) from None
    if result.get("ok") is not True:
        error = result.get("error")
        if error == _AUTH_REQUIRED:
            raise AccountToolsRefused(SIGNIN_NEEDED, SIGNIN_NEEDED_MESSAGE, 409)
        reason = error if isinstance(error, str) and error else "no reason given"
        raise AccountToolsRefused(
            LISTING_FAILED,
            f"the gateway could not list the provider's tools ({reason})",
            502,
        )
    tools = result.get("tools")
    if not isinstance(tools, list):
        raise AccountToolsRefused(
            LISTING_NOT_SUPPORTED,
            "this gateway's probe does not report the tools it lists",
            502,
        )
    tools_hash = result.get("tools_hash")
    if result.get("tool_count") != len(tools) or not (
        isinstance(tools_hash, str) and _SHA256.fullmatch(tools_hash)
    ):
        raise AccountToolsRefused(
            LISTING_FAILED,
            "the gateway's listing does not hold one entry per tool, or has no "
            "tools_hash",
            502,
        )
    parsed: list[AccountTool] = []
    for tool in tools:
        item = _parse_tool(tool)
        if item is not None:
            parsed.append(item)
    return parsed


def own_tools(org, user, server_id: str) -> list[AccountTool]:
    """Return tools on ``user``'s own account at ``server_id``.

    Raises ``AccountToolsRefused`` if the server is unavailable, the caller is
    not a member, the sign-in is missing/expired, or the probe fails.
    """
    try:
        url = connect.per_user_server_url(org.pk, server_id)
    except connect.ConnectRefused as refused:
        raise AccountToolsRefused(refused.code, str(refused), refused.status) from None
    if not connect.is_member(user, org):
        raise AccountToolsRefused(
            "not_member", "not a member of this organization", 403
        )
    answer = mcp_upstream_tokens.upstream_token(str(org.pk), str(user.pk), server_id)
    if answer.access is None:
        raise AccountToolsRefused(SIGNIN_NEEDED, SIGNIN_NEEDED_MESSAGE, 409)
    entry = connect.server_entry(org.pk, server_id) or {}
    transport = entry.get("transport")
    return _probe_account_tools(
        str(org.pk),
        url,
        transport=transport if isinstance(transport, str) else "",
        bearer_token=answer.access.reveal(),
    )
