"""Tests that managed-workspace removal and member reactivation scope session
revocation to the affected organization without retiring sessions in other
organizations.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_org_and_workspaces(name_prefix: str, creator: User, ws_names: list[str]):
    org = Organization.objects.create(name=f"{name_prefix} Org")
    workspaces = [
        Workspace.objects.create(
            name=f"{name_prefix} {ws_name}",
            organization=org,
            created_by=creator,
            is_default=(idx == 0),
        )
        for idx, ws_name in enumerate(ws_names)
    ]
    return org, workspaces


def _issue_session_tokens(user: User, org_a: Organization, org_b: Organization):
    org_a_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        scoped_organization=org_a,
    )
    org_b_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        scoped_organization=org_b,
    )
    unscoped_token = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        scoped_organization=None,
    )
    for token in (org_a_token, org_b_token, unscoped_token):
        cache.set(f"access_token_{token.id}", str(user.id), timeout=300)
    cache.set(f"user_org_{user.id}", str(org_a.id), timeout=300)
    cache.set(f"user_workspace_{user.id}", "cached-ws", timeout=300)
    return org_a_token, org_b_token, unscoped_token


@pytest.mark.django_db
def test_managed_workspace_removal_preserves_other_org_sessions(
    django_capture_on_commit_callbacks,
):
    """Removing a member from managed workspaces retires only that org's sessions."""
    owner = User.objects.create_user(
        email="owner-ws-rm@futureagi.com",
        password="ownerpass123",
        name="Owner User",
    )
    ws_admin = User.objects.create_user(
        email="wsadmin-ws-rm@futureagi.com",
        password="adminpass123",
        name="WS Admin",
    )
    member = User.objects.create_user(
        email="member-ws-rm@futureagi.com",
        password="memberpass123",
        name="Multi Org Member",
    )

    org_a, [ws_a1, ws_a2] = _make_org_and_workspaces("Alpha", owner, ["WS1", "WS2"])
    org_b, [ws_b1] = _make_org_and_workspaces("Beta", owner, ["WS1"])

    ws_admin.organization = org_a
    ws_admin.organization_role = OrganizationRoles.MEMBER
    ws_admin.save(update_fields=["organization", "organization_role"])
    ws_admin_org_mem = OrganizationMembership.no_workspace_objects.create(
        user=ws_admin,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a1,
        user=ws_admin,
        organization_membership=ws_admin_org_mem,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    member.organization = org_a
    member.organization_role = OrganizationRoles.MEMBER_VIEW_ONLY
    member.save(update_fields=["organization", "organization_role"])
    member_org_a = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_a,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    member_ws_a1 = WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a1,
        user=member,
        organization_membership=member_org_a,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    member_ws_a2 = WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a2,
        user=member,
        organization_membership=member_org_a,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    member_org_b = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    member_ws_b1 = WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b1,
        user=member,
        organization_membership=member_org_b,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    org_a_token, org_b_token, unscoped_token = _issue_session_tokens(
        member, org_a, org_b
    )

    client = APIClient()
    client.force_authenticate(user=ws_admin)
    with (
        patch("sockets.membership.revalidate_user_sockets") as mock_revalidate,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(member.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org_a.id),
            HTTP_X_WORKSPACE_ID=str(ws_a1.id),
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    mock_revalidate.assert_called_once_with(member.id)

    member_ws_a1.refresh_from_db()
    member_ws_a2.refresh_from_db()
    member_ws_b1.refresh_from_db()
    assert member_ws_a1.is_active is False
    assert member_ws_a2.is_active is True
    assert member_ws_b1.is_active is True

    org_a_token.refresh_from_db()
    org_b_token.refresh_from_db()
    unscoped_token.refresh_from_db()
    assert org_a_token.is_active is False
    assert org_b_token.is_active is True
    assert unscoped_token.is_active is True

    assert cache.get(f"access_token_{org_a_token.id}") is None
    assert cache.get(f"access_token_{org_b_token.id}") == str(member.id)
    assert cache.get(f"access_token_{unscoped_token.id}") == str(member.id)
    assert cache.get(f"user_workspace_{member.id}") is None


@pytest.mark.django_db
def test_member_reactivation_preserves_other_org_sessions(
    django_capture_on_commit_callbacks,
):
    """Reactivating a member retires only that org's sessions, not other orgs'."""
    org_admin = User.objects.create_user(
        email="admin-react@futureagi.com",
        password="adminpass123",
        name="Org Admin",
    )
    member = User.objects.create_user(
        email="member-react@futureagi.com",
        password="memberpass123",
        name="Multi Org Member",
    )

    org_a, [ws_a1] = _make_org_and_workspaces("Gamma", org_admin, ["Default"])
    org_b, [ws_b1] = _make_org_and_workspaces("Delta", org_admin, ["Default"])

    org_admin.organization = org_a
    org_admin.organization_role = OrganizationRoles.OWNER
    org_admin.save(update_fields=["organization", "organization_role"])
    OrganizationMembership.no_workspace_objects.create(
        user=org_admin,
        organization=org_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )

    member.organization = org_b
    member.organization_role = OrganizationRoles.MEMBER
    member.save(update_fields=["organization", "organization_role"])
    member_org_a = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a1,
        user=member,
        organization_membership=member_org_a,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=False,
    )
    member_org_b = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b1,
        user=member,
        organization_membership=member_org_b,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    org_a_token, org_b_token, unscoped_token = _issue_session_tokens(
        member, org_a, org_b
    )

    client = APIClient()
    client.force_authenticate(user=org_admin)
    with (
        patch("sockets.membership.revalidate_user_sockets") as mock_revalidate,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.post(
            "/accounts/organization/members/reactivate/",
            {"user_id": str(member.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org_a.id),
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    mock_revalidate.assert_called_once_with(member.id)

    member_org_a.refresh_from_db()
    member_org_b.refresh_from_db()
    assert member_org_a.is_active is True
    assert member_org_b.is_active is True

    org_a_token.refresh_from_db()
    org_b_token.refresh_from_db()
    unscoped_token.refresh_from_db()
    assert org_a_token.is_active is False
    assert org_b_token.is_active is True
    assert unscoped_token.is_active is True

    assert cache.get(f"access_token_{org_a_token.id}") is None
    assert cache.get(f"access_token_{org_b_token.id}") == str(member.id)
    assert cache.get(f"access_token_{unscoped_token.id}") == str(member.id)
    assert cache.get(f"user_org_{member.id}") is None


@pytest.mark.django_db
def test_org_member_removal_keeps_user_and_other_org_sessions(
    django_capture_on_commit_callbacks,
):
    """Removing a member from one organization keeps their account, their other
    organization membership, and sessions scoped to the other organization."""
    owner = User.objects.create_user(
        email="owner-org-rm@futureagi.com",
        password="ownerpass123",
        name="Owner Org Remove",
    )
    member = User.objects.create_user(
        email="member-org-rm@futureagi.com",
        password="memberpass123",
        name="Dual Org Member",
    )

    org_a, [ws_a1] = _make_org_and_workspaces("RemoveA", owner, ["WS1"])
    org_b, [ws_b1] = _make_org_and_workspaces("RemoveB", owner, ["WS1"])

    owner.organization = org_a
    owner.organization_role = OrganizationRoles.OWNER
    owner.save(update_fields=["organization", "organization_role"])
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )

    member.organization = org_b
    member.organization_role = OrganizationRoles.MEMBER
    member.save(update_fields=["organization", "organization_role"])
    member_org_a = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a1,
        user=member,
        organization_membership=member_org_a,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    member_org_b = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b1,
        user=member,
        organization_membership=member_org_b,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    org_a_token, org_b_token, unscoped_token = _issue_session_tokens(
        member, org_a, org_b
    )

    client = APIClient()
    client.force_authenticate(user=owner)
    with (
        patch("sockets.membership.revalidate_user_sockets"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(member.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org_a.id),
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    member.refresh_from_db()
    assert member.is_active is True

    member_org_a.refresh_from_db()
    member_org_b.refresh_from_db()
    assert member_org_a.is_active is False
    assert member_org_b.is_active is True

    org_a_token.refresh_from_db()
    org_b_token.refresh_from_db()
    unscoped_token.refresh_from_db()
    assert org_a_token.is_active is False
    assert unscoped_token.is_active is False
    assert org_b_token.is_active is True

    assert cache.get(f"access_token_{org_a_token.id}") is None
    assert cache.get(f"access_token_{unscoped_token.id}") is None
    assert cache.get(f"access_token_{org_b_token.id}") == str(member.id)
    assert cache.get(f"user_org_{member.id}") is None


@pytest.mark.django_db
def test_deactivate_and_invited_team_delete_preserve_other_org_sessions(
    django_capture_on_commit_callbacks,
):
    """Deactivating or removing an invited member from one organization keeps
    their user account and sessions scoped to their other organization."""
    owner = User.objects.create_user(
        email="owner-deact@futureagi.com",
        password="ownerpass123",
        name="Owner Deact",
    )
    member = User.objects.create_user(
        email="member-deact@futureagi.com",
        password="memberpass123",
        name="Member Deact",
    )

    org_a, [ws_a1] = _make_org_and_workspaces("DeactA", owner, ["WS1"])
    org_b, [ws_b1] = _make_org_and_workspaces("DeactB", owner, ["WS1"])

    owner.organization = org_a
    owner.organization_role = OrganizationRoles.OWNER
    owner.save(update_fields=["organization", "organization_role"])
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )

    member.organization = org_b
    member.organization_role = OrganizationRoles.MEMBER
    member.save(update_fields=["organization", "organization_role"])
    member_org_a = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a1,
        user=member,
        organization_membership=member_org_a,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    member_org_b = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_b,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b1,
        user=member,
        organization_membership=member_org_b,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    org_a_token, org_b_token, unscoped_token = _issue_session_tokens(
        member, org_a, org_b
    )

    client = APIClient()
    client.force_authenticate(user=owner)
    with (
        patch("sockets.membership.revalidate_user_sockets"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = client.delete(
            f"/accounts/team/users/{member.id}/",
            HTTP_X_ORGANIZATION_ID=str(org_a.id),
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    member.refresh_from_db()
    assert member.is_active is True
    assert OrganizationMembership.no_workspace_objects.filter(
        user=member, organization=org_b, is_active=True
    ).exists()

    org_a_token.refresh_from_db()
    org_b_token.refresh_from_db()
    unscoped_token.refresh_from_db()
    assert org_a_token.is_active is False
    assert unscoped_token.is_active is False
    assert org_b_token.is_active is True
    assert cache.get(f"access_token_{org_b_token.id}") == str(member.id)
