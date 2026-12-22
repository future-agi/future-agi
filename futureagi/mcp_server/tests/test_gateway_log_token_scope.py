"""An MCP OAuth token reads gateway logs and analytics of its own workspace only.

An Owner's or Admin's console session reads the whole organization's request
logs (``agentcc/request_log_scope.py``). An OAuth token is granted to an MCP
client for one workspace, so the gateway tools keep to that workspace.
"""

import pytest

from agentcc.tests.test_request_log_workspace_visibility import (
    ALL_ROWS,
    GLOBAL_ROLES,
    ORG_ROWS,
    WINDOW,
    _actor,
)
from agentcc.tests.test_request_log_workspace_visibility import scope as scope
from mcp_server.api_executor import DjangoAPIExecutor, MCPRequestContext
from mcp_server.generated_registry import registry
from mcp_server.mcp_app import _authenticate_via_oauth, _clear_context
from mcp_server.oauth_utils import generate_oauth_token

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


def _oauth_context(actor, organization, workspace):
    """The MCP context of a real OAuth access token granted for ``workspace``."""
    token, _ = generate_oauth_token(
        user_id=actor.id,
        org_id=organization.id,
        workspace_id=workspace.id,
        client_id="request-log-scope-client",
        scope=["gateway"],
        session_hash=actor.get_session_auth_hash(),
    )
    context = _authenticate_via_oauth(token)
    assert context is not None
    assert context.workspace == workspace
    assert context.oauth_scopes == frozenset({"gateway"})
    return context


def _tool(context, name, **arguments):
    return DjangoAPIExecutor().execute_sync(registry.get(name), arguments, context)


def _tool_reads(context):
    """What the shipped gateway tools return: listed request ids, analytics total."""
    listed = _tool(context, "list_gateway_request_logs", limit=100)
    overview = _tool(context, "get_gateway_analytics", **WINDOW)
    return (
        sorted(row["request_id"] for row in listed["results"]),
        overview["total_requests"]["value"],
    )


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_global_role_oauth_token_reads_only_its_own_workspace(scope, role, level):
    actor, _ = _actor(scope.organization, role, level)
    try:
        second = _oauth_context(actor, scope.organization, scope.second)
        assert _tool_reads(second) == (["scope-second"], 1)
        empty = _oauth_context(actor, scope.organization, scope.empty)
        assert _tool_reads(empty) == ([], 0)
        # The default workspace also shows the rows with no workspace, as before.
        default = _oauth_context(actor, scope.organization, scope.default)
        assert _tool_reads(default) == (ORG_ROWS, 2)
        # The same tools called without an OAuth token read like the console.
        session = MCPRequestContext(actor, scope.organization, scope.second)
        assert _tool_reads(session) == (ALL_ROWS, 3)
    finally:
        _clear_context()
