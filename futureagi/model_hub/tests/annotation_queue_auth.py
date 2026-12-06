"""Real workspace viewers and JWT clients for queue authorization tests."""

import uuid

from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def create_workspace_viewer(organization, workspace, *, email_prefix):
    viewer = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=viewer,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=viewer,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return viewer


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
