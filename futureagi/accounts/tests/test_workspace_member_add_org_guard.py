"""Regression tests for workspace member add refusal on removed org members,
adding people whose invite is still open, effective member_count,
deactivated-account filtering, and departed inviter redaction."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.utils import build_invite_accept_link
from tfc.constants.levels import Level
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


def _second_workspace(organization, user):
    return Workspace.objects.create(
        organization=organization,
        name="Second workspace",
        is_default=False,
        created_by=user,
    )


def _invite_waiting_person(client, organization, workspace, email):
    """Invite ``email`` to ``workspace`` and return the account and the invite."""
    resp = client.post(
        "/accounts/organization/invite/",
        {
            "emails": [email],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    return (
        User.objects.get(email=email),
        OrganizationInvite.objects.get(
            organization=organization, target_email=email, status=InviteStatus.PENDING
        ),
    )


def _add_members(client, workspace, *emails):
    return client.post(
        _members_url(workspace),
        {
            "users": [
                {"email": email, "role": OrganizationRoles.WORKSPACE_MEMBER}
                for email in emails
            ]
        },
        format="json",
    )


def test_person_with_an_open_invite_can_be_added_to_a_further_workspace(
    auth_client, organization, workspace, user
):
    second = _second_workspace(organization, user)
    person, invite = _invite_waiting_person(
        auth_client, organization, workspace, "waiting-person@example.com"
    )
    link = build_invite_accept_link(person, offer=invite)

    resp = _add_members(auth_client, second, person.email)

    assert resp.status_code == status.HTTP_201_CREATED, resp.content
    (added,) = resp.json()["result"]["added_users"]
    assert added["email"] == person.email
    assert added["action"] == "added"
    assert not person.can_access_workspace(second)

    # The link that was already handed out still accepts the invite.
    uid, token = link.rstrip("/").rsplit("/", 2)[-2:]
    accepted = APIClient().post(
        f"/accounts/accept-invitation/{uid}/{token}/",
        {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"},
        format="json",
    )
    assert accepted.status_code == status.HTTP_200_OK, accepted.content

    person = User.objects.get(pk=person.pk)
    assert person.can_access_workspace(workspace)
    assert person.can_access_workspace(second)
    seat = WorkspaceMembership.no_workspace_objects.get(workspace=second, user=person)
    assert seat.role == OrganizationRoles.WORKSPACE_MEMBER
    assert seat.organization_membership.is_active


def test_waiting_and_active_people_are_added_in_one_request(
    auth_client, organization, workspace, user
):
    second = _second_workspace(organization, user)
    waiting, _invite = _invite_waiting_person(
        auth_client, organization, workspace, "waiting-in-list@example.com"
    )
    active = _make_user(organization, "active-in-list@example.com")
    _make_org_membership(active, organization)

    resp = _add_members(auth_client, second, waiting.email, active.email)

    assert resp.status_code == status.HTTP_201_CREATED, resp.content
    assert {row["email"] for row in resp.json()["result"]["added_users"]} == {
        waiting.email,
        active.email,
    }
    assert (
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=second, user__in=[waiting, active], is_active=True
        ).count()
        == 2
    )


def test_cancelling_the_invite_takes_the_further_workspace_away(
    auth_client, organization, workspace, user
):
    second = _second_workspace(organization, user)
    person, invite = _invite_waiting_person(
        auth_client, organization, workspace, "cancelled-person@example.com"
    )
    resp = _add_members(auth_client, second, person.email)
    assert resp.status_code == status.HTTP_201_CREATED, resp.content

    cancelled = auth_client.delete(
        "/accounts/organization/invite/cancel/",
        {"invite_id": str(invite.id)},
        format="json",
    )

    assert cancelled.status_code == status.HTTP_200_OK, cancelled.content
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=person, is_active=True
    ).exists()
    refused = _add_members(auth_client, second, person.email)
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content


def test_removed_member_with_an_older_open_invite_is_still_refused(
    auth_client, organization, workspace, user
):
    second = _second_workspace(organization, user)
    removed = _make_user(organization, "removed-with-invite@example.com")
    om = _make_org_membership(removed, organization)
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=removed.email,
        level=Level.MEMBER,
        workspace_access=[],
        invited_by=user,
    )
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        created_at=timezone.now() - timedelta(days=1)
    )
    OrganizationMembership.no_workspace_objects.filter(pk=om.pk).update(
        is_active=False, updated_at=timezone.now()
    )

    resp = _add_members(auth_client, second, removed.email)

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=second, user=removed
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
