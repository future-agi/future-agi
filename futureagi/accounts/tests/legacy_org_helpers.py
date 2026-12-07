"""Accounts whose legacy ``User.organization`` FK names one organization while
they work in another.

Used by the tests that check reads, writes and billing follow the
organization authentication resolved for the request, never the FK.
"""

import uuid

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

PASSWORD = "testpassword123"


def org_with_workspace(name):
    """An organization with an Owner and an active default workspace."""
    org = Organization.objects.create(name=name)
    founder = User.objects.create_user(
        email=f"founder-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Founder",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=founder,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace = Workspace.objects.create(
        name=f"{name} default",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=founder,
    )
    return org, workspace


def member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, *, still_in_a=True):
    """A Member of B whose legacy FK names A. With ``still_in_a`` they are
    also an active Member of A; without it they were removed from A, so
    their membership rows there are inactive."""
    user = _make_workspace_user(
        org_a,
        ws_a,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="fk-a-member",
    )
    if not still_in_a:
        OrganizationMembership._base_manager.filter(
            user=user, organization=org_a
        ).update(is_active=False)
        WorkspaceMembership._base_manager.filter(
            user=user, workspace__organization=org_a
        ).update(is_active=False)
    membership_b = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws_b,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership_b,
        is_active=True,
    )
    user.refresh_from_db()
    assert user.organization_id == org_a.id
    return user


def user_key(user, organization, workspace):
    """A user API key ``user`` made in ``organization``: it acts as them."""
    return OrgApiKey.no_workspace_objects.create(
        name=f"fk-a key {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
        enabled=True,
    )


def key_headers(key):
    return {"HTTP_X_API_KEY": key.api_key, "HTTP_X_SECRET_KEY": key.secret_key}


def signed_in(user, organization, workspace):
    """A client signed in through POST /accounts/token/, asking for
    ``organization`` and ``workspace`` on every request."""
    return _jwt_client(user, organization, workspace)
