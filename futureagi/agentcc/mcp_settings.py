"""Saved MCP server credentials: shown as a placeholder, kept on save.

The gateway sends an MCP server's ``auth.token`` (bearer) or ``auth.key``
(API key) to the server's URL. A read of the org config shows each saved one
as the placeholder, whatever the reader's role. A save that sends the
placeholder back keeps the value saved for the same server, as long as the
server keeps the URL it was saved with. Any other change of URL needs the
value entered again.
"""

import copy
from collections.abc import Mapping
from typing import Any

from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

# The auth values of an MCP server that are credentials.
MCP_CREDENTIAL_KEYS = ("token", "key")

# What a read shows in place of each saved MCP server credential: the
# org-config placeholder, which carries no part of the value.
MCP_CREDENTIAL_PLACEHOLDER = ENCRYPTED_SENTINEL


class MCPCredentialNotKept(ValueError):
    """A placeholder was sent where no saved value can be kept."""


def _holds_value(value: object) -> bool:
    # An empty value reads back as stored, so a read tells a cleared field
    # from a saved one. Masking and restoring share this, so a read sent back
    # unchanged always restores what is saved.
    return not (value is None or (isinstance(value, str) and not value.strip()))


def masked_mcp_settings(mcp: Any) -> Any:
    """A copy of ``mcp`` with each saved server credential as the placeholder.

    ``mcp`` itself is left unchanged. Everything else reads back as stored.
    """
    masked = copy.deepcopy(mcp)
    servers = masked.get("servers") if isinstance(masked, dict) else None
    if not isinstance(servers, dict):
        return masked
    for server in servers.values():
        auth = server.get("auth") if isinstance(server, dict) else None
        if not isinstance(auth, dict):
            continue
        for key in MCP_CREDENTIAL_KEYS:
            if _holds_value(auth.get(key)):
                auth[key] = MCP_CREDENTIAL_PLACEHOLDER
    return masked


def mcp_server_with_saved_credentials(server_id: str, sent: Any, saved: Any) -> Any:
    """``sent`` server settings with each placeholder put back as ``saved`` has it.

    ``saved`` is the server of the same ID in the active version, or None. A
    placeholder keeps the saved value only while the server URL stays the
    one it was saved with. Otherwise MCPCredentialNotKept is raised, naming
    the server ID and the field only.
    """
    auth = sent.get("auth") if isinstance(sent, Mapping) else None
    if not isinstance(auth, Mapping):
        return sent
    sent_back = [
        key
        for key in MCP_CREDENTIAL_KEYS
        if auth.get(key) == MCP_CREDENTIAL_PLACEHOLDER
    ]
    if not sent_back:
        return sent
    saved_auth = saved.get("auth") if isinstance(saved, Mapping) else None
    restored = dict(auth)
    for key in sent_back:
        prior = saved_auth.get(key) if isinstance(saved_auth, Mapping) else None
        if not _holds_value(prior) or sent.get("url") != saved.get("url"):
            message = (
                f"Enter mcp.servers.{server_id}.auth.{key} again. A saved value "
                "is kept only for the same server and URL."
            )
            raise MCPCredentialNotKept(message)
        restored[key] = prior
    return {**sent, "auth": restored}


def mcp_with_saved_credentials(sent: Any, saved: Any) -> Any:
    """``sent`` MCP settings with each server placeholder put back as saved.

    ``saved`` is the MCP section of the active version, or None. See
    ``mcp_server_with_saved_credentials`` for the rule.
    """
    servers = sent.get("servers") if isinstance(sent, Mapping) else None
    if not isinstance(servers, Mapping):
        return sent
    saved_servers = saved.get("servers") if isinstance(saved, Mapping) else None
    if not isinstance(saved_servers, Mapping):
        saved_servers = {}
    return {
        **sent,
        "servers": {
            server_id: mcp_server_with_saved_credentials(
                server_id, server, saved_servers.get(server_id)
            )
            for server_id, server in servers.items()
        },
    }
