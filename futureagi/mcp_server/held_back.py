"""Account for full-access agent credentials at dispatch, never from a response."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from rest_framework.exceptions import PermissionDenied

from accounts.models import OrgApiKey
from simulate.selectors.held_back import CODING_AGENT_TOOL_GROUPS
from simulate.services.harness_verify import mark_full_scope_read

if TYPE_CHECKING:
    from mcp_server.api_executor import MCPRequestContext

NO_CASE_DATA_TOOLS = frozenset(
    {
        # Returns one installation feature flag (reading_enabled), no tenant records.
        "get_agent_connect_availability",
    }
)


def agent_read_marker(
    context: MCPRequestContext,
    name: str,
    arguments: dict[str, Any],
) -> Callable[[], None] | None:
    scopes = context.oauth_scopes
    if scopes is not None:
        if scopes <= CODING_AGENT_TOOL_GROUPS:
            return None
        # The executor checks the resolved tenant. Don't let an unbound token
        # fall back to user preferences, or a path/query argument name another tenant.
        target = arguments.get("workspace_id")
        if context.workspace is None or (
            target is not None and str(target) != str(context.workspace.pk)
        ):
            raise PermissionDenied("Access denied to this workspace")
        if name not in NO_CASE_DATA_TOOLS:
            # A workspace-less annotation queue can return calls across the org.
            return partial(mark_full_scope_read, context.organization.pk)
    elif getattr(context.api_key, "type", None) == "mcp":
        return mcp_key_read_marker(context.api_key)
    return None


def mcp_key_read_marker(key: OrgApiKey) -> Callable[[], None]:
    # SDK run/call detail constrains the run's organization, not its workspace.
    # Both marks belong to the organization authenticated before the handler ran.
    return partial(mark_full_scope_read, key.organization_id)
