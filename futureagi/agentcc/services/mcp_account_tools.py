"""The tools on a person's own account at a sign-in (per-person) MCP server.

The gateway's organization tool list never holds these: it lists a per-person
server's tools only for a caller with the person's own account
(agentcc-gateway pool_per_user.go), and the console's admin reads carry no
person. So a drawer that lists them reads them here, the way an add lists a
key app's tools: through the gateway's connection probe
(``connector_tool_listing``), with the person's own token
(``mcp_upstream_tokens``), which the gateway uses for that one probe and never
stores or logs. Neither does this module: no token value is logged, returned
or named in an error.
"""

from dataclasses import dataclass

from agentcc.services import connector_tool_listing, mcp_upstream_tokens
from agentcc.services import mcp_upstream_oauth as connect

# The person's own sign-in cannot be used: none, expired, revoked or refused
# by the vendor. Signing in again is the way forward.
SIGNIN_NEEDED = "signin_needed"
SIGNIN_NEEDED_MESSAGE = (
    "Your sign-in has expired or was removed, so the app's tools could not be "
    "listed. Sign in again to list them."
)


@dataclass(frozen=True)
class AccountTool:
    name: str
    title: str
    description: str
    read_only: bool
    destructive: bool

    def body(self) -> dict:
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


def own_tools(org, user, server_id: str) -> list[AccountTool]:
    """The tools ``user``'s own account at ``server_id`` lists, in the order
    the app lists them. Raises ``AccountToolsRefused``."""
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
    try:
        listing = connector_tool_listing.list_tools(
            str(org.pk),
            url,
            transport=transport if isinstance(transport, str) else "",
            auth={"type": "bearer", "value": answer.access.reveal()},
        )
    except connector_tool_listing.ListingError as e:
        if e.code == connector_tool_listing.CREDENTIAL_REJECTED:
            raise AccountToolsRefused(
                SIGNIN_NEEDED, SIGNIN_NEEDED_MESSAGE, 409
            ) from None
        raise AccountToolsRefused(e.code, str(e), e.status) from None
    return [
        AccountTool(
            name=tool.name,
            title=tool.title,
            description=tool.description,
            read_only=tool.read_only,
            destructive=tool.destructive,
        )
        for tool in listing.tools
        if tool.valid_name
    ]
