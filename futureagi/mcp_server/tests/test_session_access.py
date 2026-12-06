"""Who may list and revoke MCP sessions through the dashboard endpoints."""

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

PASSWORD = "testpassword123"


def _make_user(organization, workspace, *, org_role, org_level, ws_role, ws_level):
    """Create a user with real org and workspace memberships."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership

    user = User.objects.create_user(
        email=f"mcp-sessions-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="MCP sessions user",
        organization=organization,
        organization_role=org_role,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": ws_role,
            "level": ws_level,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return user


def _jwt_client(user, organization, workspace):
    """Log in through /accounts/token/ so the real auth class runs."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def other_workspace_session(user, workspace):
    """An active session in a second workspace of the same organization."""
    from accounts.models.workspace import Workspace

    organization = user.organization
    other_workspace = Workspace.objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    set_workspace_context(
        workspace=other_workspace, organization=organization, user=user
    )
    connection = MCPConnection(
        user=user,
        organization=organization,
        workspace=other_workspace,
        connection_mode="stdio",
    )
    connection.save()
    session = MCPSession.objects.create(
        connection=connection,
        user=user,
        organization=organization,
        workspace=other_workspace,
        transport="stdio",
    )
    clear_workspace_context()
    yield session
    clear_workspace_context()


@pytest.fixture
def member_client(organization, workspace):
    """A write-capable member whose only workspace is the default one."""
    member = _make_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    return _jwt_client(member, organization, workspace)


@pytest.fixture
def admin_client(organization, workspace):
    """An organization Admin signed in to the default workspace."""
    admin = _make_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    return _jwt_client(admin, organization, workspace)


@pytest.mark.django_db
def test_member_cannot_list_sessions_of_other_workspace(
    member_client, other_workspace_session
):
    response = member_client.get("/mcp/sessions/")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert str(other_workspace_session.id) not in str(response.data)


@pytest.mark.django_db
def test_member_cannot_revoke_session_of_other_workspace(
    member_client, other_workspace_session
):
    response = member_client.delete(f"/mcp/sessions/{other_workspace_session.id}/")

    assert response.status_code in (
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    )
    other_workspace_session.refresh_from_db()
    assert other_workspace_session.status == "active"
    assert other_workspace_session.ended_at is None


@pytest.mark.django_db
def test_admin_can_list_and_revoke_session_of_other_workspace(
    admin_client, other_workspace_session
):
    listed = admin_client.get("/mcp/sessions/")

    assert listed.status_code == status.HTTP_200_OK
    listed_ids = {row["id"] for row in listed.data["result"]}
    assert str(other_workspace_session.id) in listed_ids

    revoked = admin_client.delete(f"/mcp/sessions/{other_workspace_session.id}/")

    assert revoked.status_code == status.HTTP_200_OK
    other_workspace_session.refresh_from_db()
    assert other_workspace_session.status == "revoked"
    assert other_workspace_session.ended_at is not None
