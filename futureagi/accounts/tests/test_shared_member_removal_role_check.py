"""Shared role check tests across single removal, bulk removal, and deactivation."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.organization_access import (
    can_manage_member,
    target_membership_level,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _setup_org_and_actors():
    org = Organization.objects.create(name=f"SharedRoleOrg-{uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)

    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    owner_om, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=owner,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=owner,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": owner_om,
            "is_active": True,
        },
    )

    admin = User.objects.create_user(
        email=f"admin-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Admin",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
        is_active=True,
    )
    admin_om, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=admin,
        organization=org,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=admin,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": admin_om,
            "is_active": True,
        },
    )
    return org, ws, owner, admin


def _client_for(user, org, ws) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(ws.id),
    )
    return client


def _make_target(org, ws, *, mode: str, inviter: User) -> User:
    target = User.objects.create_user(
        email=f"target-{mode}-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name=f"Target {mode}",
        organization=org,
        organization_role=(
            OrganizationRoles.ADMIN
            if mode in ("active_admin", "inactive_admin")
            else OrganizationRoles.MEMBER
        ),
        is_active=(mode in ("active_admin", "active_member")),
    )
    if mode == "active_admin":
        om_role, om_level, om_active = OrganizationRoles.ADMIN, Level.ADMIN, True
    elif mode == "inactive_admin":
        om_role, om_level, om_active = OrganizationRoles.ADMIN, Level.ADMIN, False
    elif mode == "invited_admin":
        om_role, om_level, om_active = OrganizationRoles.MEMBER, Level.MEMBER, False
    else:
        om_role, om_level, om_active = OrganizationRoles.MEMBER, Level.MEMBER, True

    om, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=target,
        organization=org,
        defaults={"role": om_role, "level": om_level, "is_active": om_active},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=target,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": om,
            "is_active": om_active,
        },
    )
    if mode == "invited_admin":
        OrganizationInvite.objects.create(
            organization=org,
            target_email=target.email,
            level=Level.ADMIN,
            workspace_access=[
                {"workspace_id": str(ws.id), "level": Level.WORKSPACE_ADMIN}
            ],
            invited_by=inviter,
            status=InviteStatus.PENDING,
        )
    return target


@pytest.mark.parametrize("mode", ["active_admin", "inactive_admin", "invited_admin"])
def test_admin_is_refused_consistently_across_removal_bulk_and_deactivation(mode):
    org, ws, owner, admin = _setup_org_and_actors()
    target = _make_target(org, ws, mode=mode, inviter=owner)
    admin_client = _client_for(admin, org, ws)

    assert target_membership_level(target, org, include_pending_invites=True) == (
        Level.ADMIN
    )
    assert can_manage_member(admin, target, org, include_pending_invites=True) is False
    assert can_manage_member(owner, target, org, include_pending_invites=True) is True

    # 1. Single deactivation
    deact = admin_client.post(
        "/accounts/user/deactivate/", {"user_id": str(target.id)}, format="json"
    )
    assert deact.status_code == status.HTTP_403_FORBIDDEN, deact.content

    # 2. Single legacy removal
    rem = admin_client.post(
        "/accounts/user/delete/", {"user_id": str(target.id)}, format="json"
    )
    assert rem.status_code == status.HTTP_403_FORBIDDEN, rem.content

    # 3. Single RBAC removal
    rbac_rem = admin_client.delete(
        "/accounts/organization/members/remove/",
        {"user_id": str(target.id)},
        format="json",
    )
    assert rbac_rem.status_code == status.HTTP_403_FORBIDDEN, rbac_rem.content

    # 4. Bulk removal
    bulk = admin_client.delete(
        "/accounts/delete-users/",
        {"user_ids": [str(target.id)]},
        format="json",
    )
    assert bulk.status_code == status.HTTP_200_OK, bulk.content
    assert bulk.json()[0]["error"] == (
        "You cannot delete a user at or above your own level."
    )
    assert User.objects.filter(pk=target.pk).exists()


def test_admin_can_deactivate_lower_rank_member():
    org, ws, owner, admin = _setup_org_and_actors()
    member = _make_target(org, ws, mode="active_member", inviter=owner)
    admin_client = _client_for(admin, org, ws)

    assert can_manage_member(admin, member, org, include_pending_invites=True) is True
    resp = admin_client.post(
        "/accounts/user/deactivate/", {"user_id": str(member.id)}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    om = OrganizationMembership.no_workspace_objects.get(user=member, organization=org)
    assert om.is_active is False


def test_owner_cannot_remove_member_with_pending_admin_invite_from_only_workspace():
    org, ws, owner, _admin = _setup_org_and_actors()
    member = _make_target(org, ws, mode="active_member", inviter=owner)
    OrganizationInvite.objects.create(
        organization=org,
        target_email=member.email,
        level=Level.ADMIN,
        workspace_access=[{"workspace_id": str(ws.id), "level": Level.WORKSPACE_ADMIN}],
        invited_by=owner,
        status=InviteStatus.PENDING,
    )
    owner_client = _client_for(owner, org, ws)

    with patch(
        "accounts.views.workspace_management.get_current_workspace",
        return_value=ws,
    ):
        delete_resp = owner_client.post(
            "/accounts/user/delete/", {"user_id": str(member.id)}, format="json"
        )

    assert delete_resp.status_code == status.HTTP_400_BAD_REQUEST, delete_resp.content
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=ws, is_active=True, deleted=False
    ).exists()

    team_resp = owner_client.delete(
        f"/accounts/team/users/{member.id}/?workspace_id={ws.id}"
    )

    assert team_resp.status_code == status.HTTP_400_BAD_REQUEST, team_resp.content
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=ws, is_active=True, deleted=False
    ).exists()
