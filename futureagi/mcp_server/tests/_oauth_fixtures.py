"""Shared MCP OAuth test helpers. All users, workspaces and tokens are synthetic.

The live-token record is written with a literal prefix and the provider's
existing hash helper. test_oauth_bearer_auth.py checks the prefix matches the
provider's.
"""

import uuid

from django.core.cache import cache

from mcp_server.oauth_provider import _access_token_hash
from mcp_server.oauth_utils import generate_oauth_token

LIVE_ACCESS_PREFIX = "mcp_oauth_access_live:"


def record_live(token, connection_id, ttl=3600):
    """Record ``token`` as issued, not revoked and bound to ``connection_id``,
    as the provider does."""
    key = f"{LIVE_ACCESS_PREFIX}{_access_token_hash(token)}"
    cache.set(key, str(connection_id), ttl)
    return token


def grant_connection(user_id, org_id, workspace_id):
    """The user's MCP connection for the workspace (the organization default
    when None), made enabled when there is none, as SDK consent makes it."""
    from accounts.models.workspace import Workspace
    from mcp_server.models.connection import MCPConnection

    workspaces = Workspace.objects.all()
    if workspace_id:
        workspace = workspaces.filter(id=workspace_id).first()
    else:
        workspace = workspaces.filter(
            organization_id=org_id, is_default=True, is_active=True
        ).first()
    connection, _ = MCPConnection.no_workspace_objects.get_or_create(
        user_id=user_id,
        workspace=workspace,
        deleted=False,
        defaults={"organization_id": org_id},
    )
    return connection


def live_oauth_token(user_id, org_id, workspace_id, *args, **kwargs):
    """generate_oauth_token, with the token recorded as live and bound to the
    user's connection for its workspace."""
    token, expires_at = generate_oauth_token(
        user_id, org_id, workspace_id, *args, **kwargs
    )
    record_live(token, grant_connection(user_id, org_id, workspace_id).id)
    return token, expires_at


def consented_connection_id(user_id, org_id, workspace_id):
    """The connection id SDK consent stamps on a code, found or made the way
    the approve view does. None when consent would refuse."""
    from mcp_server.oauth_provider import _grant_connection

    return _grant_connection(
        str(user_id),
        str(org_id),
        str(workspace_id) if workspace_id else None,
        create=True,
    )


def workspace_member(organization, name="workspace-member"):
    """A member-level user whose only workspace is a non-default one, so their
    access to it comes from the workspace membership alone.

    Returns the user, the workspace and the workspace membership."""
    from accounts.models import User
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email=f"{name}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=name,
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    own_workspace = Workspace.objects.create(
        name=f"{name} workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=member,
    )
    ws_membership = WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=own_workspace,
        role="Workspace Admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
        organization_membership=org_membership,
    )
    return member, own_workspace, ws_membership


def remove_from_workspace(ws_membership):
    ws_membership.is_active = False
    ws_membership.save(update_fields=["is_active"])
