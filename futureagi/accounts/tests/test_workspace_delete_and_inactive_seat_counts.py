"""Tests for workspace deletion last-seat protection and inactive workspace seat counting."""

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.error_codes import get_error_message


def _make_org_and_users():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"ws-seat-org-{suffix}")
    ws_default = Workspace.no_workspace_objects.create(
        name="Default", organization=org, is_default=True, is_active=True
    )
    ws_extra = Workspace.no_workspace_objects.create(
        name=f"Extra-{suffix}", organization=org, is_default=False, is_active=True
    )
    ws_inactive = Workspace.no_workspace_objects.create(
        name=f"Inactive-{suffix}", organization=org, is_default=False, is_active=False
    )

    owner = User.objects.create(
        email=f"owner-{suffix}@example.com",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    owner.set_password("TestPass123!")
    owner.save()
    OrganizationMembership.no_workspace_objects.create(
        user=owner, organization=org, role=OrganizationRoles.OWNER, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=ws_default,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=ws_extra,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )

    member = User.objects.create(
        email=f"member-{suffix}@example.com",
        organization=org,
        organization_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    member.set_password("TestPass123!")
    member.save()
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )

    ws_admin = User.objects.create(
        email=f"wsadmin-{suffix}@example.com",
        organization=org,
        organization_role=OrganizationRoles.WORKSPACE_ADMIN,
    )
    ws_admin.set_password("TestPass123!")
    ws_admin.save()
    OrganizationMembership.no_workspace_objects.create(
        user=ws_admin,
        organization=org,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=ws_admin,
        workspace=ws_default,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=ws_admin,
        workspace=ws_extra,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        is_active=True,
    )
    return org, ws_default, ws_extra, ws_inactive, owner, ws_admin, member


def _client_for(user, org, ws):
    clear_workspace_context()
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(ws.id),
    )
    return client


@pytest.mark.django_db
def test_workspace_delete_refuses_when_member_would_be_stranded():
    org, ws_default, ws_extra, _ws_inactive, owner, _ws_admin, member = (
        _make_org_and_users()
    )
    # Member only belongs to ws_extra and org has no active default workspace fallback.
    ws_default.is_default = False
    ws_default.save(update_fields=["is_default"])
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_extra,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    client = _client_for(owner, org, ws_default)
    try:
        resp = client.delete(f"/accounts/workspaces/{ws_extra.id}/")
    finally:
        clear_workspace_context()

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert "no default workspace" in str(resp.data).lower()
    ws_extra.refresh_from_db()
    assert ws_extra.is_active is True


@pytest.mark.django_db
def test_workspace_delete_succeeds_when_all_members_keep_another_active_seat():
    org, ws_default, ws_extra, _ws_inactive, owner, _ws_admin, member = (
        _make_org_and_users()
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_default,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_extra,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    client = _client_for(owner, org, ws_default)
    try:
        resp = client.delete(f"/accounts/workspaces/{ws_extra.id}/")
    finally:
        clear_workspace_context()

    assert resp.status_code == status.HTTP_200_OK, resp.content
    ws_extra.refresh_from_db()
    assert ws_extra.is_active is False


@pytest.mark.django_db
def test_workspace_member_removal_ignores_inactive_workspace_seats():
    org, _ws_default, ws_extra, ws_inactive, owner, _ws_admin, member = (
        _make_org_and_users()
    )
    # Member has one active seat (ws_extra) and one seat in an inactive workspace.
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_extra,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_inactive,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    client = _client_for(owner, org, ws_extra)
    try:
        resp = client.delete(f"/accounts/workspaces/{ws_extra.id}/members/{member.id}/")
    finally:
        clear_workspace_context()

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(resp.data)


@pytest.mark.django_db
def test_remove_from_managed_workspaces_ignores_inactive_workspace_seats():
    from accounts.views.rbac_views import MemberRemoveAPIView
    from tfc.utils.general_methods import GeneralMethods

    org, _ws_default, ws_extra, ws_inactive, _owner, ws_admin, member = (
        _make_org_and_users()
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_extra,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_inactive,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )
    resp = MemberRemoveAPIView()._remove_from_managed_workspaces(
        GeneralMethods(),
        org,
        member.id,
        [ws_extra.id],
        actor=ws_admin,
        allow_legacy_only=False,
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data
    assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(resp.data)
