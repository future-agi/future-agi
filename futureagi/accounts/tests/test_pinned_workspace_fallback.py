import uuid

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.views.user import get_user_info
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


@pytest.mark.django_db
def test_removed_pinned_workspace_falls_back_to_accessible_workspace():
    tag = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"Pinned Fallback Org {tag}")
    user = User.objects.create_user(
        email=f"pinned-{tag}@futureagi.com",
        password="testpassword123",
        name="Pinned Fallback User",
        organization=org,
    )
    org_membership = OrganizationMembership.all_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    Workspace.no_workspace_objects.create(
        name="Default WS",
        organization=org,
        is_default=True,
        is_active=True,
    )
    pinned_ws = Workspace.no_workspace_objects.create(
        name="Pinned WS",
        organization=org,
        is_default=False,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=pinned_ws,
        organization_membership=org_membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=False,
    )
    other_ws = Workspace.no_workspace_objects.create(
        name="Other Accessible WS",
        organization=org,
        is_default=False,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=other_ws,
        organization_membership=org_membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    user.config = {"currentWorkspaceId": str(pinned_ws.id)}
    user.save(update_fields=["config"])

    request = APIRequestFactory().get("/accounts/user-info/")
    force_authenticate(request, user=user)
    request.organization = org
    request.workspace = None

    resp = get_user_info(request)

    assert resp.status_code == 200, resp.data
    assert resp.data["default_workspace_id"] == str(other_ws.id)
    assert resp.data["default_workspace_name"] == other_ws.name
