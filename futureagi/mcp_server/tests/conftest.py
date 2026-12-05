import pytest
from django.core.cache import cache

from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Each test starts with empty limiter and throttle counters, so the
    registration and token limits only trip where a test sets them up."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def mcp_connection(user, workspace):
    """Create an MCP connection for testing."""
    org = user.organization
    set_workspace_context(workspace=workspace, organization=org, user=user)

    conn = MCPConnection(
        user=user,
        organization=org,
        workspace=workspace,
        connection_mode="stdio",
    )
    conn.save()

    config = MCPToolGroupConfig(connection=conn)
    config.save()

    yield conn
    clear_workspace_context()


@pytest.fixture
def mcp_session(mcp_connection):
    """Create an MCP session for testing."""
    return MCPSession.objects.create(
        connection=mcp_connection,
        user=mcp_connection.user,
        organization=mcp_connection.organization,
        workspace=mcp_connection.workspace,
        transport="stdio",
    )


@pytest.fixture
def signed_in_client(user, workspace):
    """API client carrying the user's own sign-in, as the web app sends it.

    ``auth_client`` forces the user in with no token, the way a connected app's
    call reaches the API, so endpoints that need the user's own sign-in refuse it.
    """
    from tfc.tests.sign_in import password_sign_in

    return password_sign_in(user, workspace)
