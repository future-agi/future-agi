"""Real workspace viewers, members and JWT clients for queue authorization tests."""

import uuid

from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _create_workspace_user(
    organization,
    workspace,
    *,
    email_prefix,
    name,
    org_role,
    org_level,
    workspace_role,
    workspace_level,
):
    member = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=name,
        organization=organization,
        organization_role=org_role,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": workspace_role,
            "level": workspace_level,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return member


def create_workspace_viewer(organization, workspace, *, email_prefix):
    return _create_workspace_user(
        organization,
        workspace,
        email_prefix=email_prefix,
        name="Workspace Viewer",
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        workspace_role=OrganizationRoles.WORKSPACE_VIEWER,
        workspace_level=Level.WORKSPACE_VIEWER,
    )


def create_workspace_member(organization, workspace, *, email_prefix):
    """A non-admin who can write to ``workspace``."""
    return _create_workspace_user(
        organization,
        workspace,
        email_prefix=email_prefix,
        name="Workspace Member",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace_role=OrganizationRoles.WORKSPACE_MEMBER,
        workspace_level=Level.WORKSPACE_MEMBER,
    )


def jwt_workspace_client(user, organization, workspace):
    client = APIClient()
    login_resp = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login_resp.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client
