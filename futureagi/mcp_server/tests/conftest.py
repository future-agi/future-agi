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


class _MemoryGrants:
    """The row functions of ``provider_refresh_grants`` without a database.

    The rules are the same, but any connection id is accepted, a missing one too,
    and ``rotate`` does not look at the expiry.
    A token that a test wrote straight into the cache is not known here.
    """

    def __init__(self):
        self.families = {}
        self.tokens = {}

    def find(self, *, token_hash):
        from mcp_server.provider_refresh_grants import StoredRefresh

        row = self.tokens.get(token_hash)
        if row is None:
            return None
        family = self.families[row["family_id"]]
        return StoredRefresh(
            family_id=row["family_id"],
            grant_id=family["grant_id"],
            client_id=family["client_id"],
            connection_id=str(family["connection_id"]),
            user_id="memory-user",
            organization_id="memory-organization",
            workspace_id=None,
            scope=None,
            expires_at=row["expires_at"],
            used=row["used"],
            revoked=family["reason"] is not None,
        )

    def issue(
        self, *, family_id, connection_id, client_id, scope, token_hash, expires_at
    ):
        self.families[family_id] = self._family(family_id, connection_id, client_id)
        self.tokens[token_hash] = self._token(family_id, expires_at)

    def discard(self, *, family_id):
        self.families.pop(family_id, None)
        self.tokens = {
            token_hash: row
            for token_hash, row in self.tokens.items()
            if row["family_id"] != family_id
        }

    def rotate(
        self,
        *,
        family_id,
        grant_id,
        connection_id,
        client_id,
        scope,
        token_hash,
        token_expires_at,
        recorded,
        successor_hash,
        successor_expires_at,
        publish,
    ):
        from mcp_server.provider_refresh_grants import GrantUnavailableError

        family = self.families.get(family_id) or self._family(
            grant_id, connection_id, client_id
        )
        row = self.tokens.get(token_hash) or self._token(family_id, token_expires_at)
        if (
            family["reason"] is not None
            or family["client_id"] != client_id
            or row["used"]
            or (recorded and token_hash not in self.tokens)
        ):
            raise GrantUnavailableError
        # Nothing is recorded if this raises.
        publish()
        self.families[family_id] = family
        self.tokens[token_hash] = {**row, "used": True}
        self.tokens[successor_hash] = self._token(family_id, successor_expires_at)

    def end(
        self,
        *,
        family_id,
        reason,
        grant_id=None,
        connection_id=None,
        client_id="",
        scope=(),
    ):
        family = self.families.setdefault(
            family_id, self._family(grant_id or family_id, connection_id, client_id)
        )
        family["reason"] = family["reason"] or reason

    @staticmethod
    def _family(grant_id, connection_id, client_id):
        return {
            "grant_id": grant_id,
            "connection_id": connection_id,
            "client_id": client_id,
            "reason": None,
        }

    @staticmethod
    def _token(family_id, expires_at):
        return {"family_id": family_id, "expires_at": expires_at, "used": False}


@pytest.fixture
def memory_grants(monkeypatch):
    """For suites of the OAuth provider that use synthetic ids and no database."""
    from mcp_server import provider_refresh_grants

    grants = _MemoryGrants()
    for name in ("find", "issue", "discard", "rotate", "end"):
        monkeypatch.setattr(provider_refresh_grants, name, getattr(grants, name))
    return grants
