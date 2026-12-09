"""A workspace seat ranks at the lower of its stored level and the level its
role text names, never above Workspace Admin.

A seat whose role text names a lower level than the one it stores ranks,
admits and grants at the level of its text. An organization role written as a
seat's text names the workspace role it maps to. Organization ranks are
unchanged.
"""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.offboarding import organization_level, workspace_rank
from accounts.tests.test_offboard_actor_rank import (  # noqa: F401
    act_as,
    assert_refused,
    local_only,
    person,
)
from accounts.tests.test_role_change_actor_rank import (
    INVITE_URL,
    act_as_workspace_admin,
    assert_forbidden,
    assert_unseated,
    members_url,
    remove_from_workspace,
    rewrite_ws_role,
    seat,
    second_seat,
    unseated,
    workspace_invite,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import can_invite_at_level, get_effective_workspace_level

pytestmark = pytest.mark.django_db

ORG_ROLE_TEXT = pytest.mark.parametrize(
    "text", ["Owner", "Admin"], ids=["owner-text", "admin-text"]
)


def set_seat(member, workspace, *, role, level):
    """The live seat reads ``role`` while its stored level is ``level``."""
    WorkspaceMembership._base_manager.filter(user=member, workspace=workspace).update(
        role=role, level=level
    )
    row = seat(member, workspace)
    assert (row.role, row.level, row.is_active) == (role, level, True)
    return row


def act_as_lowered_seat(user, organization, workspace):
    """An organization Member whose seat text was lowered to workspace_member
    while its stored level still reads Workspace Admin."""
    act_as(user, organization, Level.MEMBER)
    return set_seat(
        user, workspace, role="workspace_member", level=Level.WORKSPACE_ADMIN
    )


def act_as_org_role_text_seat(user, organization, workspace, text):
    """An organization Member whose seat text is an organization role."""
    act_as(user, organization, Level.MEMBER)
    return set_seat(user, workspace, role=text, level=None)


def org_invite(client, email, workspace):
    with patch("accounts.views.rbac_views.send_invite_email", return_value=True):
        return client.post(
            INVITE_URL,
            {
                "emails": [email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {"workspace_id": str(workspace.pk), "level": Level.VIEWER}
                ],
            },
            format="json",
        )


def seat_by_invite(client, member, role, workspace):
    with patch("accounts.views.workspace_management.email_helper"):
        return workspace_invite(client, member, role, workspace)


def new_email(name):
    return f"rank-{name}-{uuid.uuid4().hex[:6]}@futureagi.com"


# --- role text workspace_member, stored level Workspace Admin --------------------


def test_member_text_seat_at_admin_level_ranks_as_member(user, organization, workspace):
    row = act_as_lowered_seat(user, organization, workspace)
    assert workspace_rank("Member", user, workspace) == Level.WORKSPACE_MEMBER
    assert get_effective_workspace_level(user, workspace.pk) == Level.WORKSPACE_MEMBER
    assert row.effective_level == Level.WORKSPACE_MEMBER


def test_workspace_invite_refuses_member_text_seat_at_admin_level(
    auth_client, user, organization, workspace
):
    act_as_lowered_seat(user, organization, workspace)
    target = unseated(organization, Level.MEMBER, "lowered-wi")
    response = seat_by_invite(
        auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
    )
    assert_refused(response)
    assert_unseated(target, workspace)


def test_ws_members_add_refuses_member_text_seat_at_admin_level(
    auth_client, user, organization, workspace
):
    act_as_lowered_seat(user, organization, workspace)
    target = unseated(organization, Level.MEMBER, "lowered-wm")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert_refused(response)
    assert_unseated(target, workspace)


def test_org_invite_refuses_member_text_seat_at_admin_level(
    auth_client, user, organization, workspace
):
    act_as_lowered_seat(user, organization, workspace)
    email = new_email("lowered-invite")
    response = org_invite(auth_client, email, workspace)
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert not OrganizationInvite._base_manager.filter(
        organization=organization, target_email=email
    ).exists()
    assert not User.objects.filter(email=email).exists()


def test_workspace_admin_may_change_member_text_seat_at_admin_level(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = person(
        organization, workspace, Level.MEMBER, "lowered-target", Level.WORKSPACE_MEMBER
    )
    set_seat(target, workspace, role="workspace_member", level=Level.WORKSPACE_ADMIN)
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    changed = seat(target, workspace)
    assert (changed.role, changed.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)


# --- role text Owner or Admin, no stored level ------------------------------------


@ORG_ROLE_TEXT
def test_org_role_text_seat_ranks_at_most_workspace_admin(
    user, organization, workspace, text
):
    row = act_as_org_role_text_seat(user, organization, workspace, text)
    rank = workspace_rank("Member", user, workspace)
    assert rank == Level.WORKSPACE_ADMIN
    assert not can_invite_at_level(rank, Level.OWNER)
    # It ranks as Workspace Admin but is not a Workspace Admin seat, so the
    # permission checks read it as a Member.
    assert get_effective_workspace_level(user, workspace.pk) == Level.WORKSPACE_MEMBER
    assert row.effective_level == Level.WORKSPACE_ADMIN


@ORG_ROLE_TEXT
def test_org_role_text_seat_cannot_lower_a_peer_workspace_admin(
    auth_client, user, organization, workspace, text
):
    act_as_org_role_text_seat(user, organization, workspace, text)
    peer = person(
        organization,
        workspace,
        Level.MEMBER,
        f"text-peer-{text.lower()}",
        Level.WORKSPACE_ADMIN,
    )
    response = rewrite_ws_role(
        auth_client, workspace, peer, OrganizationRoles.WORKSPACE_MEMBER
    )
    assert_refused(response)
    kept = seat(peer, workspace)
    assert (kept.role, kept.level) == ("workspace_admin", Level.WORKSPACE_ADMIN)


@ORG_ROLE_TEXT
def test_org_role_text_seat_cannot_remove_a_peer_workspace_admin(
    auth_client, user, organization, workspace, text
):
    act_as_org_role_text_seat(user, organization, workspace, text)
    peer = person(
        organization,
        workspace,
        Level.MEMBER,
        f"text-remove-{text.lower()}",
        Level.WORKSPACE_ADMIN,
    )
    second_seat(organization, user, peer, Level.WORKSPACE_ADMIN)
    response = remove_from_workspace(auth_client, workspace, peer)
    assert_forbidden(response, "WS_ADMIN_REQUIRED")
    assert seat(peer, workspace).is_active


# --- controls: a genuine workspace admin and an organization Admin ----------------


def test_live_workspace_admin_still_seats_a_member(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    invited = unseated(organization, Level.MEMBER, "live-clamp-wi")
    response = seat_by_invite(
        auth_client, invited, OrganizationRoles.WORKSPACE_MEMBER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    created = seat(invited, workspace)
    assert created.role == OrganizationRoles.WORKSPACE_MEMBER
    assert created.level_or_legacy == Level.WORKSPACE_MEMBER

    added = unseated(organization, Level.MEMBER, "live-clamp-wm")
    response = rewrite_ws_role(
        auth_client, workspace, added, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    created = seat(added, workspace)
    assert created.role == OrganizationRoles.WORKSPACE_VIEWER
    assert created.level_or_legacy == Level.WORKSPACE_VIEWER


def test_live_workspace_admin_still_invites_into_its_workspace(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    email = new_email("live-clamp-invite")
    response = org_invite(auth_client, email, workspace)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert OrganizationInvite._base_manager.filter(
        organization=organization, target_email=email
    ).exists()


def test_org_admin_still_manages_seats(auth_client, user, organization, workspace):
    # The organization rank decides; the Admin's own seat here reads Viewer.
    act_as(user, organization, Level.ADMIN)
    set_seat(user, workspace, role="workspace_viewer", level=Level.WORKSPACE_VIEWER)
    peer = person(
        organization, workspace, Level.MEMBER, "admin-clamp-peer", Level.WORKSPACE_ADMIN
    )
    lowered = person(
        organization,
        workspace,
        Level.MEMBER,
        "admin-clamp-lowered",
        Level.WORKSPACE_MEMBER,
    )
    set_seat(lowered, workspace, role="workspace_member", level=Level.WORKSPACE_ADMIN)

    response = rewrite_ws_role(
        auth_client, workspace, peer, OrganizationRoles.WORKSPACE_MEMBER
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    changed = seat(peer, workspace)
    assert (changed.role, changed.level) == ("workspace_member", Level.WORKSPACE_MEMBER)

    response = rewrite_ws_role(
        auth_client, workspace, lowered, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    changed = seat(lowered, workspace)
    assert (changed.role, changed.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)


def test_organization_rank_ignores_seat_text(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    set_seat(user, workspace, role="workspace_viewer", level=Level.WORKSPACE_VIEWER)
    assert organization_level(user, organization) == Level.ADMIN
    assert workspace_rank("Admin", user, workspace) == Level.ADMIN
    assert get_effective_workspace_level(user, workspace.pk) == Level.ADMIN


# --- role text workspace_admin, stored level Member -------------------------------


def test_admin_text_seat_at_member_level_is_not_admitted(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.MEMBER)
    set_seat(user, workspace, role="workspace_admin", level=Level.WORKSPACE_MEMBER)

    assert_refused(auth_client.get(members_url(workspace)))

    before = workspace.description
    response = auth_client.put(
        f"/accounts/workspaces/{workspace.id}/",
        {"description": "Changed by a member"},
        format="json",
    )
    assert_refused(response)
    workspace.refresh_from_db()
    assert workspace.description == before

    target = unseated(organization, Level.MEMBER, "admin-text-wi")
    response = seat_by_invite(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert_refused(response)
    assert_unseated(target, workspace)
    assert seat(user, workspace).effective_level == Level.WORKSPACE_MEMBER


# --- the rank of one seat ---------------------------------------------------------


@pytest.mark.parametrize(
    "role,level,expected",
    [
        ("workspace_admin", Level.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN),
        ("workspace_member", Level.WORKSPACE_ADMIN, Level.WORKSPACE_MEMBER),
        ("workspace_admin", Level.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ("Workspace Admin", Level.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN),
        ("workspace_admin", None, Level.WORKSPACE_ADMIN),
        ("Owner", None, Level.WORKSPACE_ADMIN),
        ("Owner", Level.OWNER, Level.WORKSPACE_ADMIN),
        ("Admin", None, Level.WORKSPACE_ADMIN),
        ("Member", None, Level.WORKSPACE_MEMBER),
        ("Viewer", Level.WORKSPACE_ADMIN, Level.WORKSPACE_VIEWER),
        # Text that names no role, or no text, reads Workspace Viewer.
        ("Workspace Owner", Level.OWNER, Level.WORKSPACE_VIEWER),
        (None, Level.WORKSPACE_ADMIN, Level.WORKSPACE_VIEWER),
        ("", Level.WORKSPACE_ADMIN, Level.WORKSPACE_VIEWER),
    ],
)
def test_effective_seat_level_table(role, level, expected):
    from accounts.models.workspace import effective_seat_level

    row = WorkspaceMembership(role=role, level=level)
    assert row.effective_level == expected
    assert effective_seat_level(row) == expected


def test_effective_seat_level_without_a_seat():
    from accounts.models.workspace import effective_seat_level

    assert effective_seat_level(None) == 0
