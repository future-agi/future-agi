"""Removed members remain visible as Deactivated without exposing cancelled invitations."""

from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.offboarding import offboard_organization_member
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


@pytest.fixture(autouse=True)
def local_only():
    with (
        patch("accounts.views.rbac_views.send_invite_email"),
        patch("accounts.views.workspace_management.email_helper"),
        patch("accounts.views.workspace_management.track_mixpanel_event"),
        patch(
            "accounts.views.workspace_management.log_and_deduct_cost_for_resource_request",
            None,
        ),
    ):
        yield


@pytest.fixture
def member_user(user, organization, workspace):
    member = User.objects.create_user(
        email="removed-marker@futureagi.com",
        password="member-test-password",
        name="Removed Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        organization_membership=membership,
        role="Workspace Viewer",
        level=Level.WORKSPACE_VIEWER,
        is_active=True,
    )
    return member


def remove_member(client, member):
    response = client.delete(
        "/accounts/organization/members/remove/",
        {"user_id": str(member.pk)},
        format="json",
    )
    assert response.status_code == 200, response.data


def member_rows(client, filter_status=None):
    params = {"limit": 100}
    if filter_status:
        params["filter_status"] = [filter_status]
    response = client.get("/accounts/organization/members/", params)
    assert response.status_code == 200, response.data
    return response.data["result"]["results"]


def assert_removed_row(rows, member):
    matches = [row for row in rows if row["id"] == str(member.pk)]
    assert len(matches) == 1
    assert matches[0]["status"] == "Deactivated"
    assert matches[0]["type"] == "member"
    assert matches[0]["ws_level"] is None
    assert matches[0]["workspaces"] == []
    return matches[0]


def team_invite(client, email):
    response = client.post(
        "/accounts/team/users/",
        {"members": [{"email": email, "name": "Pending Member", "role": "Member"}]},
        format="json",
    )
    assert response.status_code == 201, response.data
    return User.objects.get(email=email)


def test_offboarded_removed_member_listed_as_deactivated(
    auth_client, user, member_user, organization
):
    offboard_organization_member(
        member_user, organization, actor=user, mark_removed=True
    )
    assert_removed_row(member_rows(auth_client), member_user)
    assert_removed_row(member_rows(auth_client, "Deactivated"), member_user)
    membership = OrganizationMembership.all_objects.get(
        user=member_user, organization=organization
    )
    assert membership.deleted and not membership.is_active
    assert membership.removed_at is not None
    assert membership.removed_at == membership.deleted_at


def test_api_removed_member_stamps_removed_at_and_stays_listed(
    auth_client, member_user, organization
):
    remove_member(auth_client, member_user)
    assert_removed_row(member_rows(auth_client), member_user)
    assert_removed_row(member_rows(auth_client, "Deactivated"), member_user)
    membership = OrganizationMembership.all_objects.get(
        user=member_user, organization=organization
    )
    assert not membership.is_active
    assert membership.removed_at is not None


@pytest.mark.parametrize("filter_status", [None, "Deactivated"])
def test_cancelled_invitee_hidden_while_removed_member_remains(
    auth_client, user, member_user, organization, filter_status
):
    pending = team_invite(auth_client, "cancelled-marker@futureagi.com")
    invitation = OrganizationInvite.objects.get(
        organization=organization,
        target_email=pending.email,
        status=InviteStatus.PENDING,
    )
    response = auth_client.delete(
        "/accounts/organization/invite/cancel/",
        {"invite_id": str(invitation.pk)},
        format="json",
    )
    assert response.status_code == 200, response.data
    offboard_organization_member(
        member_user, organization, actor=user, mark_removed=True
    )

    rows = member_rows(auth_client, filter_status)
    assert_removed_row(rows, member_user)
    assert pending.email not in {row["email"] for row in rows}
    membership = OrganizationMembership.all_objects.get(
        user=pending, organization=organization
    )
    assert membership.deleted
    assert membership.removed_at is None


def test_removed_members_do_not_leak_across_organizations(
    auth_client, user, member_user, organization
):
    foreign_org = Organization.objects.create(name="Foreign Removal Org")
    foreign_user = User.objects.create_user(
        email="foreign-removed@futureagi.com",
        password="member-test-password",
        name="Foreign Removed",
        organization=foreign_org,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.all_objects.create(
        user=foreign_user,
        organization=foreign_org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=True,
    )
    offboard_organization_member(
        member_user, organization, actor=user, mark_removed=True
    )
    for filter_status in (None, "Deactivated"):
        rows = member_rows(auth_client, filter_status)
        own_row = assert_removed_row(rows, member_user)
        assert own_row["org_level"] == Level.MEMBER
        assert foreign_user.email not in {row["email"] for row in rows}


def test_one_row_per_user_with_multiple_removed_memberships(
    auth_client, user, member_user, organization
):
    offboard_organization_member(
        member_user, organization, actor=user, mark_removed=True
    )
    removed = OrganizationMembership.all_objects.get(
        user=member_user, organization=organization
    )
    OrganizationMembership.all_objects.create(
        user=member_user,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=False,
        deleted=True,
        deleted_at=removed.deleted_at,
        removed_at=removed.removed_at,
    )
    for filter_status in (None, "Deactivated"):
        row = assert_removed_row(member_rows(auth_client, filter_status), member_user)
        assert row["org_level"] == Level.VIEWER


def test_live_membership_wins_over_removed_history(
    auth_client, user, member_user, organization
):
    offboard_organization_member(
        member_user, organization, actor=user, mark_removed=True
    )
    removed = OrganizationMembership.all_objects.get(
        user=member_user, organization=organization
    )
    OrganizationMembership.objects.create(
        user=member_user,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    OrganizationMembership.all_objects.create(
        user=member_user,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=False,
        deleted=True,
        deleted_at=removed.deleted_at,
        removed_at=removed.removed_at,
    )
    rows = [row for row in member_rows(auth_client) if row["id"] == str(member_user.pk)]
    assert len(rows) == 1
    assert rows[0]["status"] == "Active"
    assert rows[0]["org_level"] == Level.VIEWER
    assert str(member_user.pk) not in {
        row["id"] for row in member_rows(auth_client, "Deactivated")
    }


def test_reactivate_clears_removed_at_on_offboarded_member(
    auth_client, user, member_user, organization
):
    offboard_organization_member(
        member_user, organization, actor=user, mark_removed=True
    )
    response = auth_client.post(
        "/accounts/organization/members/reactivate/",
        {"user_id": str(member_user.pk)},
        format="json",
    )
    assert response.status_code == 200, response.data
    membership = OrganizationMembership.all_objects.get(
        user=member_user, organization=organization
    )
    assert membership.is_active is True
    assert membership.deleted is False
    assert membership.removed_at is None
