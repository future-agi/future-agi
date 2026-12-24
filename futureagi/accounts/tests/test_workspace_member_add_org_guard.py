"""Regression tests for workspace member add refusal on removed org members,
effective member_count, deactivated-account filtering, and departed inviter redaction."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from accounts.utils import build_invite_accept_link
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

REMOVALS = [
    pytest.param({"is_active": False}, id="deactivated"),
    pytest.param({"deleted": True}, id="deleted"),
]


def _members_url(workspace):
    return f"/accounts/workspaces/{workspace.id}/members/"


def _workspaces_url():
    return "/accounts/workspaces/"


def _make_user(
    organization, email, *, is_active=True, invited_by=None, activated_at=None
):
    u = User.objects.create_user(
        email=email,
        password="Password-123!",
        name=email.split("@")[0].title(),
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=is_active,
        invited_by=invited_by,
    )
    if activated_at is not None:
        User.objects.filter(pk=u.pk).update(activated_at=activated_at)
        u.refresh_from_db()
    return u


def _make_org_membership(user, organization):
    return OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )


def _make_seat(workspace, user, org_membership=None, *, invited_by=None):
    return WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=user,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_membership,
        invited_by=invited_by,
        is_active=True,
    )


@pytest.mark.parametrize("removal", REMOVALS)
def test_post_workspace_member_refuses_removed_org_member_without_unlinked_seat(
    auth_client, organization, workspace, removal
):
    removed = _make_user(organization, "removed-member@example.com")
    om = _make_org_membership(removed, organization)
    OrganizationMembership.no_workspace_objects.filter(pk=om.pk).update(**removal)

    resp = auth_client.post(
        _members_url(workspace),
        {
            "users": [
                {"email": removed.email, "role": OrganizationRoles.WORKSPACE_MEMBER}
            ]
        },
        format="json",
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=workspace, user=removed, is_active=True
    ).exists()


def _invite(client, workspace, email, org_level=Level.MEMBER):
    with patch("accounts.utils.email_helper"):
        resp = client.post(
            "/accounts/organization/invite/",
            {
                "emails": [email],
                "org_level": org_level,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
            },
            format="json",
        )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    return User.objects.get(email=email)


def _add(client, workspace, *emails, role=OrganizationRoles.WORKSPACE_MEMBER):
    resp = client.post(
        _members_url(workspace),
        {"users": [{"email": email, "role": role} for email in emails]},
        format="json",
    )
    assert resp.status_code == status.HTTP_201_CREATED, resp.content
    return [row["action"] for row in resp.json()["result"]["added_users"]]


def test_an_invited_person_can_be_added_to_a_second_workspace_before_accepting(
    auth_client, api_client, organization, workspace
):
    second = Workspace.objects.create(name="Second", organization=organization)
    colleague = _make_user(organization, "colleague@example.com")
    _make_org_membership(colleague, organization)
    invitee = _invite(auth_client, workspace, "waiting@example.com")
    invite = OrganizationInvite.pending_for(invitee).get()
    emailed_link = build_invite_accept_link(invitee, offer=invite, mailbox_only=True)

    assert _add(auth_client, second, invitee.email, colleague.email) == [
        "added",
        "added",
    ]

    seat = WorkspaceMembership.no_workspace_objects.get(workspace=second, user=invitee)
    assert seat.is_active is False
    assert seat.organization_membership.user_id == invitee.pk
    invite.refresh_from_db()
    assert {entry["workspace_id"] for entry in invite.workspace_access} == {
        str(workspace.id),
        str(second.id),
    }

    # The link sent before the second workspace was added opens both.
    uid, token = emailed_link.split("/")[-2:]
    accepted = api_client.post(
        f"/accounts/accept-invitation/{uid}/{token}/",
        {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
        format="json",
    )
    assert accepted.status_code == status.HTTP_200_OK, accepted.content
    assert set(
        WorkspaceMembership.no_workspace_objects.filter(
            user=invitee, is_active=True
        ).values_list("workspace_id", flat=True)
    ) == {workspace.id, second.id}


def test_adding_an_invited_person_to_the_invited_workspace_sets_the_role_they_get(
    auth_client, workspace
):
    invitee = _invite(auth_client, workspace, "waiting@example.com")
    viewer = OrganizationRoles.WORKSPACE_VIEWER

    assert _add(auth_client, workspace, invitee.email) == ["already_member"]
    assert _add(auth_client, workspace, invitee.email, role=viewer) == ["role_updated"]

    seat = WorkspaceMembership.no_workspace_objects.get(
        workspace=workspace, user=invitee
    )
    assert (seat.is_active, seat.level) == (False, Level.WORKSPACE_VIEWER)
    invite = OrganizationInvite.pending_for(invitee).get()
    assert invite.workspace_access == [
        {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
    ]


def test_an_invited_person_gets_back_a_seat_a_cancelled_invitation_left(
    auth_client, organization, workspace
):
    second = Workspace.objects.create(name="Second", organization=organization)
    invitee = _invite(auth_client, second, "waiting@example.com")
    cancelled = auth_client.delete(
        "/accounts/organization/invite/cancel/",
        {"invite_id": str(OrganizationInvite.pending_for(invitee).get().pk)},
        format="json",
    )
    assert cancelled.status_code == status.HTTP_200_OK, cancelled.content
    seat = WorkspaceMembership._base_manager.get(workspace=second, user=invitee)
    assert seat.deleted
    _invite(auth_client, workspace, invitee.email)

    assert _add(auth_client, second, invitee.email) == ["added"]

    seat.refresh_from_db()
    assert (seat.deleted, seat.is_active) == (False, False)


@pytest.mark.parametrize("offered", [Level.ADMIN, Level.MEMBER])
def test_a_workspace_admin_changes_only_their_workspace_on_an_invitation(
    auth_client, organization, workspace, offered
):
    second = Workspace.objects.create(name="Second", organization=organization)
    ws_admin = _make_workspace_user(
        organization,
        second,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="ws-admin",
    )
    invitee = _invite(auth_client, workspace, "waiting@example.com", offered)
    invites = OrganizationInvite.pending_for(invitee)
    before = invites.get().workspace_access

    resp = _jwt_client(ws_admin, organization, second).post(
        _members_url(second), {"users": [{"email": invitee.email}]}, format="json"
    )

    after = invites.get()
    assert after.level == offered
    if offered == Level.ADMIN:
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
        assert after.workspace_access == before
        return
    assert resp.status_code == status.HTTP_201_CREATED, resp.content
    entries = {e["workspace_id"]: e["level"] for e in after.workspace_access}
    assert entries.pop(str(second.id)) == Level.WORKSPACE_MEMBER
    assert entries == {e["workspace_id"]: e["level"] for e in before}


def test_adding_a_person_does_not_renew_their_expired_invitation(
    auth_client, organization, workspace
):
    second = Workspace.objects.create(name="Second", organization=organization)
    invitee = _invite(auth_client, workspace, "waiting@example.com")
    invites = OrganizationInvite.pending_for(invitee)
    invites.update(created_at=timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 1))

    # As in v1.68.0: resending the invitation later opens both workspaces.
    assert _add(auth_client, second, invitee.email) == ["added"]

    invite = invites.get()
    assert invite.is_expired
    assert len(invite.workspace_access) == 2
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=invitee, is_active=True
    ).exists()


def test_a_former_member_with_an_invitation_left_open_is_not_added(
    auth_client, organization, workspace
):
    former = _make_user(organization, "former@example.com")
    om = _make_org_membership(former, organization)
    OrganizationMembership.no_workspace_objects.filter(pk=om.pk).update(is_active=False)
    left_open = OrganizationInvite.objects.create(
        organization=organization,
        target_email=former.email,
        level=Level.MEMBER,
        workspace_access=[],
    )

    resp = auth_client.post(
        _members_url(workspace), {"users": [{"email": former.email}]}, format="json"
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert not WorkspaceMembership.no_workspace_objects.filter(user=former).exists()
    left_open.refresh_from_db()
    assert left_open.workspace_access == []


def test_a_person_whose_invitation_was_cancelled_is_not_added(
    auth_client, organization, workspace
):
    second = Workspace.objects.create(name="Second", organization=organization)
    invitee = _invite(auth_client, workspace, "waiting@example.com")
    OrganizationInvite.pending_for(invitee).update(status=InviteStatus.CANCELLED)

    resp = auth_client.post(
        _members_url(second), {"users": [{"email": invitee.email}]}, format="json"
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=second, user=invitee
    ).exists()


def test_workspace_member_list_hides_staff_disabled_account_but_keeps_pending_invitee(
    auth_client, organization, workspace, user
):
    disabled = _make_user(
        organization,
        "staff-disabled@example.com",
        is_active=False,
        activated_at=timezone.now(),
    )
    disabled_om = _make_org_membership(disabled, organization)
    _make_seat(workspace, disabled, disabled_om)

    pending = _make_user(
        organization,
        "pending-invitee@example.com",
        is_active=False,
        invited_by=user,
    )
    pending_om = _make_org_membership(pending, organization)
    _make_seat(workspace, pending, pending_om, invited_by=user)

    resp = auth_client.get(_members_url(workspace))
    assert resp.status_code == status.HTTP_200_OK, resp.content
    emails = {m["email"] for m in resp.json()["result"]["members"]}
    assert "staff-disabled@example.com" not in emails
    assert "pending-invitee@example.com" in emails


def test_workspace_list_member_count_excludes_removed_org_members_and_disabled_accounts(
    auth_client, organization, workspace, user
):
    active = _make_user(organization, "active-count@example.com")
    _make_seat(workspace, active, _make_org_membership(active, organization))

    removed = _make_user(organization, "removed-count@example.com")
    removed_om = _make_org_membership(removed, organization)
    _make_seat(workspace, removed, removed_om)
    OrganizationMembership.no_workspace_objects.filter(pk=removed_om.pk).update(
        is_active=False
    )

    disabled = _make_user(
        organization,
        "disabled-count@example.com",
        is_active=False,
        activated_at=timezone.now(),
    )
    _make_seat(workspace, disabled, _make_org_membership(disabled, organization))

    pending = _make_user(
        organization,
        "pending-count@example.com",
        is_active=False,
        invited_by=user,
    )
    _make_seat(workspace, pending, _make_org_membership(pending, organization))

    members_resp = auth_client.get(_members_url(workspace))
    assert members_resp.status_code == status.HTTP_200_OK, members_resp.content
    listed_total = members_resp.json()["result"]["total"]

    ws_resp = auth_client.get(_workspaces_url())
    assert ws_resp.status_code == status.HTTP_200_OK, ws_resp.content
    ws_entry = next(
        w
        for w in ws_resp.json()["result"]["workspaces"]
        if w["id"] == str(workspace.id)
    )
    assert ws_entry["member_count"] == listed_total


def test_workspace_member_list_redacts_invited_by_when_inviter_left_org(
    auth_client, organization, workspace, user
):
    departed_inviter = _make_user(organization, "departed-inviter@example.com")
    inviter_om = _make_org_membership(departed_inviter, organization)
    OrganizationMembership.no_workspace_objects.filter(pk=inviter_om.pk).update(
        is_active=False
    )

    member_from_departed = _make_user(organization, "from-departed@example.com")
    _make_seat(
        workspace,
        member_from_departed,
        _make_org_membership(member_from_departed, organization),
        invited_by=departed_inviter,
    )

    member_from_active = _make_user(organization, "from-active@example.com")
    _make_seat(
        workspace,
        member_from_active,
        _make_org_membership(member_from_active, organization),
        invited_by=user,
    )

    resp = auth_client.get(_members_url(workspace))
    assert resp.status_code == status.HTTP_200_OK, resp.content
    by_email = {m["email"]: m for m in resp.json()["result"]["members"]}
    assert by_email["from-departed@example.com"]["invited_by"] is None
    assert by_email["from-active@example.com"]["invited_by"] == user.name
