import datetime

import pytest
from django.core.cache import cache

from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.rate_limiter import _day_key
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
def seed_call_counts(organization):
    def seed(count):
        minute_key = f"mcp_rl:min:{organization.id}"
        day_key = _day_key(str(organization.id), datetime.datetime.now(datetime.UTC))
        cache.delete(minute_key)
        cache.set(day_key, count, timeout=None)
        return minute_key, day_key

    return seed


@pytest.fixture
def other_workspace_member(organization):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email="workspace-member@example.com",
        name="Workspace member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=member, organization=organization
    )
    workspace = Workspace.objects.create(
        name="Second workspace", organization=organization, created_by=member
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace, user=member, organization_membership=membership
    )
    return member, workspace


@pytest.fixture(
    params=[("enterprise", "free"), ("enterprise", "custom"), ("free", "free")],
    ids=["enterprise-legacy-free", "enterprise-legacy-custom", "free"],
)
def subscription_plan(request, organization):
    from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier

    plan, legacy = request.param
    tier, _ = SubscriptionTier.objects.get_or_create(name=legacy, description="")
    OrganizationSubscription.objects.update_or_create(
        organization=organization, defaults={"plan": plan, "subscription_tier": tier}
    )
    return plan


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
