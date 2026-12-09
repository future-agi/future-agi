"""Role changes, seat changes and removals follow the member-removal rank rule.

The rule of ``MemberRemoveAPIView``, already applied to delete and deactivate:
the actor's rank is its live membership; an Admin acts on people ranked below
Admin, and an Owner may act on Admins and other Owners. In one workspace, two
people both below Admin compare their standing there, as
``WorkspaceMemberRoleUpdateAPIView`` does. Nobody assigns a role above their
own, and unknown roles are refused. Below Admin, only an admin of a
workspace acts on its seats, never on their own. A rank written by one route
is the rank every other check reads. The REST routes, the pending-invite
routes and the native tools follow it, and refusals use the envelope each
sibling route already returns.
"""

import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    update_member_role,
)
from accounts.tests.test_offboard_actor_rank import (  # noqa: F401
    act_as,
    assert_refused,
    local_only,
    person,
)
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from model_hub.views.scores import ScoreViewSet
from model_hub.views.version_evaluations import EndpointOriginView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tfc.permissions.rbac import CanManageTargetUser
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.tenant_scope import acts_in_organization

pytestmark = pytest.mark.django_db

LEVELS = ["org", "workspace"]
RANK_REFUSAL = f"**Error:** {CanManageTargetUser.message}"
ASSIGN_REFUSAL = f"**Error:** {get_error_message('ROLE_ASSIGN_FORBIDDEN')}"
ROLE_URL = "/accounts/user/role/update/"
MEMBER_ROLE_URL = "/accounts/organization/members/role/"
INVITE_URL = "/accounts/organization/invite/"
WORKSPACE_INVITE_URL = "/accounts/workspace/invite/"
BULK_DELETE_URL = "/accounts/delete-users/"
INVITE_RESEND_URL = "/accounts/organization/invite/resend/"
INVITE_CANCEL_URL = "/accounts/organization/invite/cancel/"
BULK_DELETE_REFUSAL = "You cannot delete a user at or above your own level."
SELF_REFUSAL = get_error_message("CANNOT_INVITE_SELF")
UPDATE_USER_URL = "/accounts/update-user/"


# --- people and rows ----------------------------------------------------------


def unseated(organization, level, name):
    """A member of the organization with no seat in any workspace."""
    role = Level.LEVEL_TO_ORG_STRING[level]
    member = User.objects.create_user(
        email=f"rank-{name}@futureagi.com",
        password="synthetic-test-password",
        name=f"Rank {name}",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member, organization=organization, role=role, level=level
    )
    return member


def legacy_person(organization, role, name):
    """An account ranked only by its organization_role: no membership rows."""
    return User.objects.create_user(
        email=f"rank-{name}@futureagi.com",
        password="synthetic-test-password",
        name=f"Rank {name}",
        organization=organization,
        organization_role=role,
    )


def act_as_workspace_admin(user, organization, workspace):
    """An organization Member who administers this one workspace."""
    act_as(user, organization, Level.MEMBER)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(level=Level.WORKSPACE_ADMIN, role="workspace_admin")


def deactivate(member, organization):
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).update(is_active=False)


def org_row(member, organization):
    return OrganizationMembership._base_manager.get(
        user=member, organization=organization
    )


def seat(member, workspace):
    return WorkspaceMembership._base_manager.get(user=member, workspace=workspace)


def set_ws_level(member, workspace, level):
    WorkspaceMembership._base_manager.filter(user=member, workspace=workspace).update(
        level=level, role=Level.to_ws_role(level)
    )


def assert_forbidden(response, code):
    expected = GeneralMethods().forbidden_response(get_error_message(code))
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data == expected.data


def assert_rank_forbidden(response):
    expected = GeneralMethods().forbidden_response(CanManageTargetUser.message)
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data == expected.data


def remove_from_organization(member, organization):
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).update(is_active=False, deleted=True)


def remove_seat_row(member, workspace):
    WorkspaceMembership._base_manager.filter(user=member, workspace=workspace).update(
        deleted=True, is_active=False
    )


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name=f"Other {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


# --- native tools: helpers ----------------------------------------------------


def run_tool(name, actor, organization, workspace, params):
    tool = registry.get(name)
    return tool.run(params, ToolContext(actor, organization, workspace))


def tool_change_role(actor, organization, workspace, target, level, new_role):
    params = {"user_id": str(target.pk), "new_role": new_role, "level": level}
    if level == "workspace":
        params["workspace_id"] = str(workspace.pk)
    return run_tool("update_user_role", actor, organization, workspace, params)


def add_member(actor, organization, workspace, target, role):
    params = {
        "workspace_id": str(workspace.pk),
        "user_id": str(target.pk),
        "role": role,
    }
    return run_tool("add_workspace_member", actor, organization, workspace, params)


def tool_invite(actor, organization, workspace, email, role="workspace_viewer"):
    params = {"emails": [email], "role": role}
    return run_tool("invite_users", actor, organization, workspace, params)


def lower_role(level):
    return "Member" if level == "org" else "workspace_viewer"


def assert_role_kept(target, workspace, org_role, ws_role):
    target.refresh_from_db()
    assert target.organization_role == org_role
    assert seat(target, workspace).role == ws_role


# --- update_user_role tool ----------------------------------------------------


@pytest.mark.parametrize("level", LEVELS)
def test_admin_role_tool_is_refused_on_an_owner(user, organization, workspace, level):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, f"owner-{level}")
    person(organization, workspace, Level.OWNER, f"second-owner-{level}")
    result = tool_change_role(
        user, organization, workspace, target, level, lower_role(level)
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert_role_kept(target, workspace, "Owner", "workspace_admin")


@pytest.mark.parametrize("level", LEVELS)
def test_admin_role_tool_is_refused_on_an_owner_with_a_stale_account_role(
    user, organization, workspace, level
):
    # The membership says Owner; the account field disagrees and must not count.
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, f"stale-owner-{level}")
    User.objects.filter(pk=target.pk).update(organization_role="Member")
    result = tool_change_role(
        user, organization, workspace, target, level, lower_role(level)
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert_role_kept(target, workspace, "Member", "workspace_admin")


@pytest.mark.parametrize("level", LEVELS)
def test_admin_role_tool_is_refused_on_a_peer_admin(
    user, organization, workspace, level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, f"peer-admin-{level}")
    result = tool_change_role(
        user, organization, workspace, target, level, lower_role(level)
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert_role_kept(target, workspace, "Admin", "workspace_admin")


@pytest.mark.parametrize("level", LEVELS)
def test_update_role_tool_admin_is_refused_on_a_peer_admin(
    user, organization, workspace, level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, f"tu-peer-{level}")
    role = "Viewer" if level == "org" else OrganizationRoles.WORKSPACE_VIEWER
    result = tool_change_role(user, organization, workspace, target, level, role)
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.ADMIN
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_update_role_tool_admin_is_refused_on_an_owner(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "tu-owner")
    result = tool_change_role(user, organization, workspace, target, "org", "Member")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.OWNER


def test_admin_role_tool_cannot_assign_owner(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "to-owner")
    result = tool_change_role(user, organization, workspace, target, "org", "Owner")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == ASSIGN_REFUSAL
    assert_role_kept(target, workspace, "Member", "workspace_member")


def test_update_role_tool_admin_cannot_assign_owner(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "tu-to-owner")
    result = tool_change_role(user, organization, workspace, target, "org", "Owner")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.MEMBER


def test_admin_role_tool_cannot_promote_itself_to_owner(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    result = tool_change_role(user, organization, workspace, user, "org", "Owner")
    assert result.is_error
    user.refresh_from_db()
    assert user.organization_role == "Admin"
    assert org_row(user, organization).level == Level.ADMIN


def test_role_tool_ranks_the_actor_by_membership(user, organization, workspace):
    # The account field says Admin; the live membership says Member.
    act_as(user, organization, Level.MEMBER)
    User.objects.filter(pk=user.pk).update(organization_role="Admin")
    user.refresh_from_db()
    target = person(organization, workspace, Level.VIEWER, "live-rank-viewer")
    result = tool_change_role(user, organization, workspace, target, "org", "Member")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    target.refresh_from_db()
    assert target.organization_role == "Viewer"


@pytest.mark.parametrize(
    "level,new_role", [("org", "Superuser"), ("workspace", "Owner")]
)
def test_role_tool_refuses_an_unknown_role(
    user, organization, workspace, level, new_role
):
    target = person(organization, workspace, Level.MEMBER, f"unknown-{level}")
    result = tool_change_role(user, organization, workspace, target, level, new_role)
    assert result.is_error and result.error_code == "VALIDATION_ERROR"
    assert_role_kept(target, workspace, "Member", "workspace_member")


@pytest.mark.parametrize("level", LEVELS)
def test_owner_role_tool_may_lower_an_admin(user, organization, workspace, level):
    target = person(organization, workspace, Level.ADMIN, f"owner-lowers-{level}")
    result = tool_change_role(
        user, organization, workspace, target, level, lower_role(level)
    )
    assert not result.is_error, result.content
    target.refresh_from_db()
    if level == "org":
        assert target.organization_role == "Member"
        assert org_row(target, organization).level == Level.MEMBER
        assert seat(target, workspace).level == Level.WORKSPACE_MEMBER
    else:
        assert seat(target, workspace).role == "workspace_viewer"
        assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


@pytest.mark.parametrize("level", LEVELS)
def test_admin_role_tool_may_change_a_member(user, organization, workspace, level):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, f"admin-changes-{level}")
    new_role = "Viewer" if level == "org" else "workspace_viewer"
    result = tool_change_role(user, organization, workspace, target, level, new_role)
    assert not result.is_error, result.content
    target.refresh_from_db()
    if level == "org":
        assert target.organization_role == "Viewer"
        assert org_row(target, organization).level == Level.VIEWER
    else:
        assert seat(target, workspace).role == "workspace_viewer"


@pytest.mark.parametrize("level", LEVELS)
def test_role_tool_refuses_a_person_removed_from_the_organization(
    user, organization, workspace, level
):
    target = person(organization, workspace, Level.MEMBER, f"removed-role-{level}")
    remove_from_organization(target, organization)
    new_role = "Viewer" if level == "org" else "workspace_viewer"
    result = tool_change_role(user, organization, workspace, target, level, new_role)
    assert result.is_error and result.error_code == "NOT_FOUND"
    target.refresh_from_db()
    assert target.organization_role == "Member"
    assert org_row(target, organization).level == Level.MEMBER


# --- add_workspace_member tool ------------------------------------------------


@pytest.mark.parametrize("target_level", [Level.OWNER, Level.ADMIN])
def test_admin_member_tool_is_refused_on_an_owner_or_peer_admin_seat(
    user, organization, workspace, target_level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, target_level, f"seat-{target_level}")
    result = add_member(user, organization, workspace, target, "workspace_viewer")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert seat(target, workspace).role == "workspace_admin"


def test_add_member_tool_admin_is_refused_on_a_peer_admin(
    user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, "ta-peer-admin")
    result = add_member(
        user, organization, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_add_member_tool_admin_is_refused_on_an_owner(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "ta-owner")
    result = add_member(
        user, organization, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_workspace_admin_member_tool_is_refused_on_a_peer_seat(organization, workspace):
    actor = person(
        organization, workspace, Level.MEMBER, "ws-admin", Level.WORKSPACE_ADMIN
    )
    peer = person(
        organization, workspace, Level.MEMBER, "ws-peer", Level.WORKSPACE_ADMIN
    )
    result = add_member(actor, organization, workspace, peer, "workspace_viewer")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert seat(peer, workspace).role == "workspace_admin"


@pytest.mark.parametrize("role", ["workspace_admin", "Owner"])
def test_member_tool_cannot_grant_above_the_actor(organization, workspace, role):
    actor = person(organization, workspace, Level.MEMBER, "grantor")
    target = unseated(organization, Level.VIEWER, "grantee")
    result = add_member(actor, organization, workspace, target, role)
    assert result.is_error
    assert result.error_code in {"PERMISSION_DENIED", "VALIDATION_ERROR"}
    assert not WorkspaceMembership.all_objects.filter(
        user=target, workspace=workspace
    ).exists()


def test_add_member_tool_cannot_assign_above_the_actor(user, organization, workspace):
    act_as(user, organization, Level.MEMBER)
    set_ws_level(user, workspace, Level.WORKSPACE_MEMBER)
    target = person(organization, workspace, Level.VIEWER, "ta-to-admin")
    result = add_member(
        user, organization, workspace, target, OrganizationRoles.WORKSPACE_ADMIN
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER


def test_workspace_admin_member_tool_cannot_grant_workspace_admin(
    organization, workspace
):
    # An organization Member who administers the workspace still grants at
    # most Member.
    actor = person(
        organization, workspace, Level.MEMBER, "ws-admin-grantor", Level.WORKSPACE_ADMIN
    )
    target = unseated(organization, Level.VIEWER, "ws-admin-grantee")
    result = add_member(actor, organization, workspace, target, "workspace_admin")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == ASSIGN_REFUSAL
    assert not WorkspaceMembership.all_objects.filter(
        user=target, workspace=workspace
    ).exists()


def test_member_tool_ranks_the_actor_by_membership(organization, workspace):
    # The account field says Member; the live membership says Viewer.
    actor = person(organization, workspace, Level.VIEWER, "live-viewer")
    User.objects.filter(pk=actor.pk).update(organization_role="Member")
    actor.refresh_from_db()
    target = unseated(organization, Level.VIEWER, "live-viewer-target")
    result = add_member(actor, organization, workspace, target, "workspace_viewer")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert not WorkspaceMembership.all_objects.filter(
        user=target, workspace=workspace
    ).exists()


def test_member_tool_refuses_an_unknown_role(user, organization, workspace):
    target = unseated(organization, Level.MEMBER, "unknown-seat")
    result = add_member(user, organization, workspace, target, "superuser")
    assert result.is_error and result.error_code == "VALIDATION_ERROR"
    assert not WorkspaceMembership.all_objects.filter(
        user=target, workspace=workspace
    ).exists()


def test_member_tool_without_an_admin_seat_cannot_restore_a_removed_seat(
    organization, workspace
):
    actor = person(organization, workspace, Level.MEMBER, "restorer")
    target = person(
        organization, workspace, Level.MEMBER, "restored", Level.WORKSPACE_ADMIN
    )
    remove_seat_row(target, workspace)
    result = add_member(actor, organization, workspace, target, "workspace_viewer")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert seat(target, workspace).deleted


def test_member_tool_cannot_restore_its_own_removed_seat(organization, workspace):
    actor = person(organization, workspace, Level.MEMBER, "self-restorer")
    remove_seat_row(actor, workspace)
    result = add_member(actor, organization, workspace, actor, "workspace_member")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert seat(actor, workspace).deleted


def test_member_tool_cannot_raise_its_own_seat(organization, workspace):
    actor = person(
        organization, workspace, Level.MEMBER, "self-raiser", Level.WORKSPACE_VIEWER
    )
    result = add_member(actor, organization, workspace, actor, "workspace_member")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert seat(actor, workspace).level == Level.WORKSPACE_VIEWER


def test_member_tool_without_a_seat_cannot_raise_a_peer_seat(organization, workspace):
    actor = unseated(organization, Level.MEMBER, "unseated-raiser")
    peer = person(
        organization, workspace, Level.MEMBER, "raised-peer", Level.WORKSPACE_VIEWER
    )
    result = add_member(actor, organization, workspace, peer, "workspace_member")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert seat(peer, workspace).level == Level.WORKSPACE_VIEWER


def test_workspace_admin_member_tool_restores_a_removed_seat_at_the_requested_level(
    organization, workspace
):
    actor = person(
        organization, workspace, Level.MEMBER, "ws-restorer", Level.WORKSPACE_ADMIN
    )
    target = person(
        organization, workspace, Level.MEMBER, "ws-restored", Level.WORKSPACE_ADMIN
    )
    remove_seat_row(target, workspace)
    result = add_member(actor, organization, workspace, target, "workspace_viewer")
    assert not result.is_error, result.content
    restored = seat(target, workspace)
    assert restored.is_active and not restored.deleted
    assert restored.level_or_legacy == Level.WORKSPACE_VIEWER


def test_member_tool_refuses_a_person_removed_from_the_organization(
    organization, workspace
):
    actor = person(
        organization, workspace, Level.MEMBER, "ws-admin-seater", Level.WORKSPACE_ADMIN
    )
    target = person(organization, workspace, Level.MEMBER, "removed-seat")
    remove_seat_row(target, workspace)
    remove_from_organization(target, organization)
    result = add_member(actor, organization, workspace, target, "workspace_viewer")
    assert result.is_error and result.error_code == "NOT_FOUND"
    assert seat(target, workspace).deleted


def test_owner_member_tool_may_change_an_admin_seat(user, organization, workspace):
    target = person(organization, workspace, Level.ADMIN, "owner-seat")
    result = add_member(user, organization, workspace, target, "workspace_member")
    assert not result.is_error, result.content
    assert seat(target, workspace).role == "workspace_member"


def test_admin_member_tool_may_change_a_member_seat(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "admin-seat")
    result = add_member(user, organization, workspace, target, "workspace_viewer")
    assert not result.is_error, result.content
    assert seat(target, workspace).role == "workspace_viewer"
    assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


def test_workspace_admin_member_tool_may_change_a_member_seat(organization, workspace):
    actor = person(
        organization, workspace, Level.MEMBER, "ws-admin-ok", Level.WORKSPACE_ADMIN
    )
    target = person(organization, workspace, Level.MEMBER, "ws-member-ok")
    result = add_member(actor, organization, workspace, target, "workspace_viewer")
    assert not result.is_error, result.content
    assert seat(target, workspace).role == "workspace_viewer"


# --- invite_users tool --------------------------------------------------------


@pytest.mark.parametrize("target_level", [Level.OWNER, Level.ADMIN])
def test_admin_invite_keeps_an_owner_or_peer_admin_seat(
    user, organization, workspace, target_level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, target_level, f"invited-{target_level}")
    result = tool_invite(user, organization, workspace, target.email)
    assert not result.is_error, result.content
    assert result.data["errors"] == []
    assert result.data["results"][0]["kept_existing_role_in"] == [workspace.name]
    assert seat(target, workspace).role == "workspace_admin"


def test_member_invite_leaves_a_removed_seat_removed(organization, workspace):
    inviter = person(organization, workspace, Level.MEMBER, "invite-restorer")
    target = person(
        organization, workspace, Level.MEMBER, "invite-restored", Level.WORKSPACE_ADMIN
    )
    WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=workspace
    ).delete()
    result = tool_invite(
        inviter, organization, workspace, target.email, "workspace_member"
    )
    assert not result.is_error, result.content
    assert result.data["errors"] == []
    assert result.data["results"][0]["kept_existing_role_in"] == [workspace.name]
    assert seat(target, workspace).deleted


def test_member_invite_cannot_restore_its_own_removed_seat(organization, workspace):
    inviter = person(organization, workspace, Level.MEMBER, "invite-self")
    WorkspaceMembership.no_workspace_objects.get(
        user=inviter, workspace=workspace
    ).delete()
    result = tool_invite(
        inviter, organization, workspace, inviter.email, "workspace_member"
    )
    # Without a live seat there, a Member seats nobody in this workspace.
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert seat(inviter, workspace).deleted


def test_admin_invite_restores_a_removed_seat_at_the_requested_level(
    user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(
        organization, workspace, Level.MEMBER, "admin-restored", Level.WORKSPACE_ADMIN
    )
    WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=workspace
    ).delete()
    result = tool_invite(
        user, organization, workspace, target.email, "workspace_member"
    )
    assert not result.is_error, result.content
    assert result.data["errors"] == []
    restored = seat(target, workspace)
    assert restored.is_active and not restored.deleted
    assert restored.level_or_legacy == Level.WORKSPACE_MEMBER


def test_owner_invite_changes_an_admin_seat(user, organization, workspace):
    target = person(organization, workspace, Level.ADMIN, "owner-invites")
    result = tool_invite(user, organization, workspace, target.email)
    assert not result.is_error, result.content
    assert result.data["errors"] == []
    assert result.data["results"][0]["kept_existing_role_in"] == []
    assert seat(target, workspace).role == "workspace_viewer"


def test_admin_invite_changes_a_member_seat(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "admin-invites")
    result = tool_invite(user, organization, workspace, target.email)
    assert not result.is_error, result.content
    assert result.data["errors"] == []
    assert result.data["results"][0]["kept_existing_role_in"] == []
    assert seat(target, workspace).role == "workspace_viewer"
    assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


@pytest.mark.parametrize("legacy_role", ["Owner", "Admin"])
def test_admin_invite_does_not_lower_a_legacy_owner_or_admin(
    user, organization, workspace, legacy_role
):
    act_as(user, organization, Level.ADMIN)
    target = legacy_person(organization, legacy_role, f"legacy-{legacy_role.lower()}")
    result = tool_invite(user, organization, workspace, target.email)
    assert result.data["errors"] == [
        {"email": target.email, "error": CanManageTargetUser.message}
    ]
    target.refresh_from_db()
    assert target.organization_role == legacy_role
    assert not OrganizationMembership._base_manager.filter(user=target).exists()
    assert not WorkspaceMembership.all_objects.filter(user=target).exists()


def test_owner_invite_may_seat_a_legacy_admin(user, organization, workspace):
    target = legacy_person(organization, "Admin", "legacy-by-owner")
    result = tool_invite(user, organization, workspace, target.email)
    assert not result.is_error, result.content
    assert result.data["errors"] == []
    assert OrganizationMembership.no_workspace_objects.filter(
        user=target, organization=organization, is_active=True
    ).exists()


def test_admin_invite_may_seat_a_legacy_member(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    target = legacy_person(organization, "Member", "legacy-member")
    result = tool_invite(user, organization, workspace, target.email)
    assert not result.is_error, result.content
    assert result.data["errors"] == []
    assert seat(target, workspace).role == "workspace_viewer"


# --- create_workspace and update_workspace tools ------------------------------


def test_create_workspace_tool_ranks_the_actor_by_membership(organization, workspace):
    # The account field says Owner; the live membership says Viewer.
    actor = person(organization, workspace, Level.VIEWER, "cw-viewer")
    User.objects.filter(pk=actor.pk).update(organization_role="Owner")
    actor.refresh_from_db()
    name = f"Rank {uuid.uuid4().hex[:6]}"
    result = run_tool(
        "create_workspace", actor, organization, workspace, {"name": name}
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert not Workspace.objects.filter(name=name, organization=organization).exists()


def test_update_workspace_tool_ranks_the_actor_by_membership(organization, workspace):
    actor = person(organization, workspace, Level.MEMBER, "uw-member")
    User.objects.filter(pk=actor.pk).update(organization_role="Admin")
    actor.refresh_from_db()
    old_name = workspace.name
    result = run_tool(
        "update_workspace",
        actor,
        organization,
        workspace,
        {"workspace_id": str(workspace.pk), "name": f"Rank {uuid.uuid4().hex[:6]}"},
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    workspace.refresh_from_db()
    assert workspace.name == old_name


def test_create_workspace_tool_admin_may_create(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    name = f"Rank {uuid.uuid4().hex[:6]}"
    result = run_tool("create_workspace", user, organization, workspace, {"name": name})
    assert not result.is_error, result.content
    assert Workspace.objects.filter(name=name, organization=organization).exists()


# --- POST /accounts/user/role/update/, organization roles ---------------------


def rest_change_role(client, member, new_role, workspace=None):
    body = {"user_id": str(member.pk), "new_role": new_role}
    if workspace is not None:
        body["workspace_id"] = str(workspace.pk)
    return client.post(ROLE_URL, body, format="json")


def test_role_update_admin_is_refused_on_an_owner(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "ru-owner")
    person(organization, workspace, Level.OWNER, "ru-second-owner")
    assert_refused(rest_change_role(auth_client, target, OrganizationRoles.MEMBER))
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.OWNER
    assert org_row(target, organization).level == Level.OWNER


def test_role_update_admin_is_refused_on_a_peer_admin(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, "ru-peer-admin")
    response = rest_change_role(auth_client, target, OrganizationRoles.MEMBER_VIEW_ONLY)
    assert_refused(response)
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.ADMIN
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_role_update_admin_cannot_assign_owner(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "ru-to-owner")
    assert_refused(rest_change_role(auth_client, target, OrganizationRoles.OWNER))
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.MEMBER


def test_role_update_owner_may_lower_an_admin(auth_client, organization, workspace):
    target = person(organization, workspace, Level.ADMIN, "ru-admin")
    response = rest_change_role(auth_client, target, OrganizationRoles.MEMBER)
    assert response.status_code == status.HTTP_200_OK, response.data
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.MEMBER
    assert org_row(target, organization).level == Level.MEMBER
    assert seat(target, workspace).level == Level.WORKSPACE_MEMBER


def test_role_update_admin_may_lower_a_member(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "ru-member")
    response = rest_change_role(auth_client, target, OrganizationRoles.MEMBER_VIEW_ONLY)
    assert response.status_code == status.HTTP_200_OK, response.data
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.MEMBER_VIEW_ONLY
    assert org_row(target, organization).level == Level.VIEWER


def test_role_update_refuses_a_person_removed_from_the_organization(
    auth_client, organization, workspace
):
    target = person(organization, workspace, Level.MEMBER, "ru-removed")
    remove_from_organization(target, organization)
    response = rest_change_role(auth_client, target, OrganizationRoles.MEMBER_VIEW_ONLY)
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.MEMBER


# --- POST /accounts/user/role/update/, workspace roles ------------------------


def test_ws_role_update_admin_is_refused_on_a_peer_admin(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, "wr-peer-admin")
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_ws_role_update_admin_is_refused_on_an_owner(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "wr-owner")
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_ws_role_update_member_without_admin_row_is_refused(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.MEMBER)
    set_ws_level(user, workspace, Level.WORKSPACE_MEMBER)
    target = person(organization, workspace, Level.VIEWER, "wr-viewer")
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_ADMIN, workspace
    )
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER


def test_ws_role_update_workspace_admin_is_refused_on_a_peer(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    peer = person(
        organization, workspace, Level.MEMBER, "wr-ws-peer", Level.WORKSPACE_ADMIN
    )
    response = rest_change_role(
        auth_client, peer, OrganizationRoles.WORKSPACE_MEMBER, workspace
    )
    assert_refused(response)
    assert seat(peer, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_ws_role_update_workspace_admin_may_change_a_member(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = person(organization, workspace, Level.MEMBER, "wr-ws-member")
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER


def test_ws_role_update_owner_may_lower_an_admin(auth_client, organization, workspace):
    target = person(organization, workspace, Level.ADMIN, "wr-admin")
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER
    assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


def test_ws_role_update_lowering_a_workspace_admin_lowers_the_level(
    auth_client, organization, workspace
):
    target = person(
        organization, workspace, Level.MEMBER, "wr-ws-admin", Level.WORKSPACE_ADMIN
    )
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).level == Level.WORKSPACE_MEMBER


def test_ws_role_update_admin_may_lower_a_member(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "wr-member")
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER


# --- POST /accounts/workspaces/<id>/members/ ----------------------------------


def members_url(workspace):
    return f"/accounts/workspaces/{workspace.id}/members/"


def rewrite_ws_role(client, workspace, member, role):
    return client.post(
        members_url(workspace),
        {"users": [{"email": member.email, "role": role}]},
        format="json",
    )


def test_ws_members_admin_is_refused_on_an_owner(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "wm-owner")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_ws_members_admin_is_refused_on_a_peer_admin(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, "wm-peer-admin")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_ws_members_admin_cannot_assign_an_owner_role(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "wm-to-owner")
    response = rewrite_ws_role(auth_client, workspace, target, OrganizationRoles.OWNER)
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_MEMBER


def test_ws_members_admin_is_refused_on_an_owner_for_a_non_text_role(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "wm-owner-number")
    response = rewrite_ws_role(auth_client, workspace, target, 5)
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


@pytest.mark.parametrize("role", ["superuser", 5])
def test_ws_members_refuses_an_unknown_role(auth_client, organization, workspace, role):
    target = person(organization, workspace, Level.MEMBER, f"wm-unknown-{role}")
    response = rewrite_ws_role(auth_client, workspace, target, role)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_MEMBER


def test_ws_members_owner_may_lower_an_admin(auth_client, organization, workspace):
    target = person(organization, workspace, Level.ADMIN, "wm-admin")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER
    assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


def test_ws_members_admin_may_lower_a_member(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "wm-member")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER


# --- DELETE /accounts/workspaces/<id>/members/<member_id>/ --------------------


def remove_seat(client, workspace, member):
    return client.delete(f"/accounts/workspaces/{workspace.id}/members/{member.id}/")


def keep_a_workspace_admin(organization, workspace, name):
    """A second admin seat keeps the last-workspace-admin guard aside."""
    return person(organization, workspace, Level.MEMBER, name, Level.WORKSPACE_ADMIN)


@pytest.mark.parametrize("target_level", [Level.OWNER, Level.ADMIN])
def test_ws_seat_remove_admin_is_refused_on_an_owner_or_peer_admin(
    auth_client, user, organization, workspace, target_level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, target_level, f"sr-{target_level}")
    keep_a_workspace_admin(organization, workspace, f"sr-keeper-{target_level}")
    assert_refused(remove_seat(auth_client, workspace, target))
    assert seat(target, workspace).is_active


def test_ws_seat_remove_workspace_admin_is_refused_on_a_peer(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    peer = keep_a_workspace_admin(organization, workspace, "sr-ws-peer")
    assert_refused(remove_seat(auth_client, workspace, peer))
    assert seat(peer, workspace).is_active


def test_ws_seat_remove_owner_may_remove_an_admin_seat(
    auth_client, organization, workspace
):
    target = person(organization, workspace, Level.ADMIN, "sr-owner-admin")
    keep_a_workspace_admin(organization, workspace, "sr-owner-keeper")
    response = remove_seat(auth_client, workspace, target)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert not seat(target, workspace).is_active


def test_ws_seat_remove_admin_may_remove_a_member_seat(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "sr-admin-member")
    response = remove_seat(auth_client, workspace, target)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert not seat(target, workspace).is_active


def test_ws_seat_remove_workspace_admin_may_leave(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    keep_a_workspace_admin(organization, workspace, "sr-leave-keeper")
    response = remove_seat(auth_client, workspace, user)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert not seat(user, workspace).is_active


# --- DELETE /accounts/workspace/<id>/members/remove/ --------------------------


def remove_from_workspace(client, workspace, target):
    return client.delete(
        f"/accounts/workspace/{workspace.pk}/members/remove/",
        {"user_id": str(target.pk)},
        format="json",
    )


def second_seat(organization, user, target, ws_level):
    """Keep the target out of the last-workspace guard."""
    other = Workspace.objects.create(
        name=f"Other {target.email}", organization=organization, created_by=user
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=target,
        workspace=other,
        defaults={
            "organization_membership": OrganizationMembership.no_workspace_objects.get(
                user=target, organization=organization
            ),
            "role": Level.to_ws_role(ws_level),
            "level": ws_level,
            "is_active": True,
        },
    )


@pytest.mark.parametrize("target_level", [Level.MEMBER, Level.VIEWER])
def test_workspace_admin_cannot_remove_a_peer_workspace_admin(
    auth_client, user, organization, workspace, target_level
):
    act_as_workspace_admin(user, organization, workspace)
    peer = person(
        organization, workspace, target_level, "ws-remove-peer", Level.WORKSPACE_ADMIN
    )
    second_seat(organization, user, peer, Level.WORKSPACE_ADMIN)
    response = remove_from_workspace(auth_client, workspace, peer)
    assert_forbidden(response, "WS_ROLE_MODIFY_FORBIDDEN")
    assert seat(peer, workspace).is_active


def test_workspace_admin_may_remove_a_workspace_member(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = person(organization, workspace, Level.MEMBER, "ws-remove-member")
    second_seat(organization, user, target, Level.WORKSPACE_MEMBER)
    response = remove_from_workspace(auth_client, workspace, target)
    assert response.status_code == 200, response.data
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=workspace, is_active=True, deleted=False
    ).exists()


def test_admin_may_remove_a_member_from_a_workspace(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "admin-ws-remove")
    second_seat(organization, user, target, Level.WORKSPACE_MEMBER)
    response = remove_from_workspace(auth_client, workspace, target)
    assert response.status_code == 200, response.data


# --- POST /accounts/organization/invite/ --------------------------------------


def rbac_invite(client, member, org_level, *seats):
    return client.post(
        INVITE_URL,
        {
            "emails": [member.email],
            "org_level": org_level,
            "workspace_access": [
                {"workspace_id": str(ws.pk), "level": level} for ws, level in seats
            ],
        },
        format="json",
    )


@pytest.mark.parametrize("target_level", [Level.OWNER, Level.ADMIN])
def test_invite_admin_cannot_restore_a_removed_owner_or_peer_admin(
    auth_client, user, organization, workspace, target_level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, target_level, f"ri-{target_level}")
    person(organization, workspace, Level.OWNER, f"ri-second-owner-{target_level}")
    deactivate(target, organization)
    response = rbac_invite(auth_client, target, Level.ADMIN)
    assert_forbidden(response, "REACTIVATE_LEVEL_FORBIDDEN")
    row = org_row(target, organization)
    assert not row.is_active and row.level == target_level


@pytest.mark.parametrize("target_level", [Level.OWNER, Level.ADMIN])
def test_invite_admin_cannot_lower_an_owner_or_peer_admin_seat(
    auth_client, user, organization, workspace, target_level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, target_level, f"ri-seat-{target_level}")
    response = rbac_invite(
        auth_client, target, Level.MEMBER, (workspace, Level.WORKSPACE_VIEWER)
    )
    assert_forbidden(response, "WS_ROLE_MODIFY_FORBIDDEN")
    assert seat(target, workspace).level == Level.WORKSPACE_ADMIN


def test_invite_admin_cannot_restore_a_peer_admin_removed_seat(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, "ri-removed-seat")
    remove_seat_row(target, workspace)
    response = rbac_invite(
        auth_client, target, Level.MEMBER, (workspace, Level.WORKSPACE_VIEWER)
    )
    assert_forbidden(response, "WS_ROLE_MODIFY_FORBIDDEN")
    assert seat(target, workspace).deleted


def test_invite_owner_may_restore_a_removed_admin(auth_client, organization, workspace):
    target = person(organization, workspace, Level.ADMIN, "ri-admin")
    deactivate(target, organization)
    response = rbac_invite(auth_client, target, Level.ADMIN)
    assert response.status_code == status.HTTP_200_OK, response.data
    row = org_row(target, organization)
    assert row.is_active and row.level == Level.ADMIN


def test_invite_admin_may_change_a_member_seat(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "ri-member")
    response = rbac_invite(
        auth_client, target, Level.MEMBER, (workspace, Level.WORKSPACE_VIEWER)
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


# --- POST /accounts/workspace/invite/ -----------------------------------------


def workspace_invite(client, member, role, workspace):
    return client.post(
        WORKSPACE_INVITE_URL,
        {"emails": [member.email], "role": role, "workspace_ids": [str(workspace.pk)]},
        format="json",
    )


@pytest.mark.parametrize("target_level", [Level.OWNER, Level.ADMIN])
def test_workspace_invite_admin_cannot_restore_a_removed_owner_or_peer_admin(
    auth_client, user, organization, workspace, target_level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, target_level, f"wi-{target_level}")
    person(organization, workspace, Level.OWNER, f"wi-second-owner-{target_level}")
    deactivate(target, organization)
    response = workspace_invite(auth_client, target, OrganizationRoles.ADMIN, workspace)
    assert_refused(response)
    row = org_row(target, organization)
    assert not row.is_active and row.level == target_level


@pytest.mark.parametrize("target_level", [Level.OWNER, Level.ADMIN])
def test_workspace_invite_admin_cannot_lower_an_owner_or_peer_admin_seat(
    auth_client, user, organization, workspace, target_level
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, target_level, f"wi-seat-{target_level}")
    response = workspace_invite(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert_refused(response)
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_ADMIN


def test_workspace_invite_owner_may_restore_a_removed_admin(
    auth_client, organization, workspace
):
    target = person(organization, workspace, Level.ADMIN, "wi-admin")
    deactivate(target, organization)
    response = workspace_invite(
        auth_client, target, OrganizationRoles.MEMBER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    row = org_row(target, organization)
    assert row.is_active and row.level == Level.MEMBER


def test_workspace_invite_admin_may_change_a_member_seat(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "wi-member")
    response = workspace_invite(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).role == OrganizationRoles.WORKSPACE_VIEWER
    assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


# --- POST /accounts/workspaces/ (create with invitations) ---------------------


def test_workspace_create_admin_cannot_invite_an_owner(auth_client, user, organization):
    act_as(user, organization, Level.ADMIN)
    name = f"Rank {uuid.uuid4().hex[:6]}"
    response = auth_client.post(
        "/accounts/workspaces/",
        {
            "name": name,
            "emails": [f"rank-new-{uuid.uuid4().hex[:6]}@futureagi.com"],
            "role": OrganizationRoles.OWNER,
        },
        format="json",
    )
    assert_forbidden(response, "INVITE_LEVEL_FORBIDDEN")
    assert not Workspace.objects.filter(name=name, organization=organization).exists()


def test_workspace_create_admin_may_seat_a_member(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    member = person(organization, workspace, Level.MEMBER, "wc-member")
    name = f"Rank {uuid.uuid4().hex[:6]}"
    response = auth_client.post(
        "/accounts/workspaces/",
        {
            "name": name,
            "emails": [member.email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    created = Workspace.objects.get(name=name, organization=organization)
    assert seat(member, created).role == OrganizationRoles.WORKSPACE_MEMBER


def test_workspace_create_owner_may_seat_a_member_as_owner(
    auth_client, organization, workspace
):
    member = person(organization, workspace, Level.MEMBER, "wc-owner-seat")
    name = f"Rank {uuid.uuid4().hex[:6]}"
    response = auth_client.post(
        "/accounts/workspaces/",
        {"name": name, "emails": [member.email], "role": OrganizationRoles.OWNER},
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    created = Workspace.objects.get(name=name, organization=organization)
    assert seat(member, created).role == OrganizationRoles.OWNER


# --- DELETE /accounts/delete-users/ -------------------------------------------


def bulk_delete(client, member):
    return client.delete(BULK_DELETE_URL, {"user_ids": [str(member.pk)]}, format="json")


@pytest.mark.parametrize("legacy_role", ["Owner", "Admin"])
def test_bulk_delete_admin_is_refused_on_a_legacy_owner_or_admin(
    auth_client, user, organization, workspace, legacy_role
):
    act_as(user, organization, Level.ADMIN)
    person(organization, workspace, Level.OWNER, f"bd-owner-{legacy_role}")
    target = legacy_person(organization, legacy_role, f"bd-legacy-{legacy_role}")
    response = bulk_delete(auth_client, target)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data == [{"user_id": str(target.pk), "error": BULK_DELETE_REFUSAL}]
    assert acts_in_organization(target, organization)


def test_bulk_delete_admin_is_refused_on_a_pending_admin_invitee(
    auth_client, user, organization
):
    act_as(user, organization, Level.ADMIN)
    invitee = User.objects.create_user(
        email="rank-bd-pending-admin@futureagi.com",
        password="synthetic-test-password",
        name="Rank pending admin",
        organization=organization,
        organization_role="Admin",
        is_active=False,
        invited_by=user,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=invitee,
        organization=organization,
        role="Admin",
        level=Level.ADMIN,
        is_active=False,
        invited_by=user,
    )
    response = bulk_delete(auth_client, invitee)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data == [{"user_id": str(invitee.pk), "error": BULK_DELETE_REFUSAL}]
    assert not org_row(invitee, organization).deleted


def test_bulk_delete_owner_may_delete_a_legacy_admin(
    auth_client, organization, workspace
):
    target = legacy_person(organization, "Admin", "bd-owner-legacy-admin")
    response = bulk_delete(auth_client, target)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data == [
        {"user_id": str(target.pk), "message": "User deleted successfully."}
    ]
    assert not acts_in_organization(target, organization)


def test_bulk_delete_admin_may_delete_a_member(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "bd-member")
    response = bulk_delete(auth_client, target)
    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data == [
        {"user_id": str(target.pk), "message": "User deleted successfully."}
    ]
    assert not acts_in_organization(target, organization)


# --- POST /accounts/organization/members/role/, workspace grants --------------


def grant(client, member, *entries):
    return client.post(
        MEMBER_ROLE_URL,
        {
            "user_id": str(member.pk),
            "org_level": Level.VIEWER,
            "workspace_access": [
                {"workspace_id": str(ws.pk), "level": level} for ws, level in entries
            ],
        },
        format="json",
    )


def test_ws_admin_member_cannot_grant_outside_their_workspaces(
    auth_client, user, organization, workspace, other_workspace
):
    # A workspace admin of ``workspace`` only, an org Member.
    act_as(user, organization, Level.MEMBER)
    target = person(organization, workspace, Level.VIEWER, "gs-viewer")
    response = grant(
        auth_client,
        target,
        (workspace, Level.WORKSPACE_VIEWER),
        (other_workspace, Level.WORKSPACE_ADMIN),
    )
    assert_forbidden(response, "ROLE_ASSIGN_FORBIDDEN")
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=other_workspace
    ).exists()


def test_ws_admin_member_may_grant_in_their_workspace(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.MEMBER)
    target = person(organization, workspace, Level.VIEWER, "gs-in-scope")
    response = grant(auth_client, target, (workspace, Level.WORKSPACE_MEMBER))
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).level == Level.WORKSPACE_MEMBER


def test_ws_admin_member_may_repeat_a_held_level_elsewhere(
    user, organization, workspace, other_workspace
):
    act_as(user, organization, Level.MEMBER)
    target = person(organization, workspace, Level.VIEWER, "gs-repeat")
    WorkspaceMembership.no_workspace_objects.create(
        user=target,
        workspace=other_workspace,
        role=Level.to_ws_role(Level.WORKSPACE_VIEWER),
        level=Level.WORKSPACE_VIEWER,
    )
    set_workspace_context(organization=organization, user=user)
    update_member_role(
        organization=organization,
        actor=user,
        target_user_id=target.pk,
        org_level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.pk), "level": Level.WORKSPACE_MEMBER},
            {"workspace_id": str(other_workspace.pk), "level": Level.WORKSPACE_VIEWER},
        ],
        workspace_access_provided=True,
    )
    assert seat(target, workspace).level == Level.WORKSPACE_MEMBER
    assert seat(target, other_workspace).level == Level.WORKSPACE_VIEWER


def test_owner_may_grant_in_any_workspace(
    user, organization, workspace, other_workspace
):
    target = person(organization, workspace, Level.VIEWER, "gs-owner")
    set_workspace_context(organization=organization, user=user)
    update_member_role(
        organization=organization,
        actor=user,
        target_user_id=target.pk,
        org_level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(other_workspace.pk), "level": Level.WORKSPACE_ADMIN}
        ],
        workspace_access_provided=True,
    )
    assert seat(target, other_workspace).level == Level.WORKSPACE_ADMIN


def test_out_of_scope_grant_raises_before_any_write(
    user, organization, workspace, other_workspace
):
    act_as(user, organization, Level.MEMBER)
    target = person(organization, workspace, Level.VIEWER, "gs-service")
    set_workspace_context(organization=organization, user=user)
    with pytest.raises(MemberRoleUpdateError) as refused:
        update_member_role(
            organization=organization,
            actor=user,
            target_user_id=target.pk,
            org_level=Level.VIEWER,
            workspace_access=[
                {
                    "workspace_id": str(other_workspace.pk),
                    "level": Level.WORKSPACE_ADMIN,
                }
            ],
            workspace_access_provided=True,
        )
    assert refused.value.code == "ROLE_ASSIGN_FORBIDDEN"
    assert refused.value.status_code == 403
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=other_workspace
    ).exists()


# --- POST /accounts/organization/members/role/, seats in one workspace --------


def test_ws_admin_member_cannot_lower_a_peer_workspace_admin_seat(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    peer = person(
        organization, workspace, Level.VIEWER, "mr-peer-level", Level.WORKSPACE_ADMIN
    )
    response = auth_client.post(
        MEMBER_ROLE_URL,
        {
            "user_id": str(peer.pk),
            "ws_level": Level.WORKSPACE_VIEWER,
            "workspace_id": str(workspace.pk),
        },
        format="json",
    )
    assert_forbidden(response, "WS_ROLE_MODIFY_FORBIDDEN")
    assert seat(peer, workspace).level == Level.WORKSPACE_ADMIN


def test_ws_admin_member_cannot_lower_a_peer_seat_through_workspace_access(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    peer = person(
        organization, workspace, Level.VIEWER, "mr-peer-access", Level.WORKSPACE_ADMIN
    )
    response = grant(auth_client, peer, (workspace, Level.WORKSPACE_VIEWER))
    assert_forbidden(response, "WS_ROLE_MODIFY_FORBIDDEN")
    assert seat(peer, workspace).level == Level.WORKSPACE_ADMIN


def test_ws_admin_member_cannot_revoke_a_peer_workspace_admin_seat(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    peer = person(
        organization, workspace, Level.VIEWER, "mr-peer-revoke", Level.WORKSPACE_ADMIN
    )
    response = grant(auth_client, peer)
    assert_forbidden(response, "WS_ROLE_MODIFY_FORBIDDEN")
    kept = seat(peer, workspace)
    assert kept.is_active and not kept.deleted
    assert kept.level == Level.WORKSPACE_ADMIN


def test_ws_admin_member_may_lower_a_member_seat(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = person(
        organization, workspace, Level.VIEWER, "mr-member-seat", Level.WORKSPACE_MEMBER
    )
    response = auth_client.post(
        MEMBER_ROLE_URL,
        {
            "user_id": str(target.pk),
            "ws_level": Level.WORKSPACE_VIEWER,
            "workspace_id": str(workspace.pk),
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


# --- pending invites: cancel and resend ----------------------------------------


def pending_invite(organization, inviter, level, name):
    return OrganizationInvite.objects.create(
        organization=organization,
        target_email=f"rank-pending-{name}@futureagi.com",
        level=level,
        workspace_access=[],
        invited_by=inviter,
    )


@pytest.mark.parametrize("invite_level", [Level.OWNER, Level.ADMIN])
def test_invite_cancel_admin_is_refused_on_an_owner_or_peer_admin_invite(
    auth_client, user, organization, invite_level
):
    act_as(user, organization, Level.ADMIN)
    invite = pending_invite(organization, user, invite_level, f"cancel-{invite_level}")
    response = auth_client.delete(
        INVITE_CANCEL_URL, {"invite_id": str(invite.pk)}, format="json"
    )
    assert_rank_forbidden(response)
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING


def test_invite_cancel_admin_may_cancel_a_member_invite(
    auth_client, user, organization
):
    act_as(user, organization, Level.ADMIN)
    invite = pending_invite(organization, user, Level.MEMBER, "cancel-member")
    response = auth_client.delete(
        INVITE_CANCEL_URL, {"invite_id": str(invite.pk)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED


def test_invite_resend_admin_cannot_lower_an_owner_invite(
    auth_client, user, organization
):
    act_as(user, organization, Level.ADMIN)
    invite = pending_invite(organization, user, Level.OWNER, "resend-owner")
    with patch("accounts.views.rbac_views.send_invite_email", return_value=True):
        response = auth_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.pk), "org_level": Level.ADMIN},
            format="json",
        )
    assert_rank_forbidden(response)
    invite.refresh_from_db()
    assert invite.level == Level.OWNER


def test_invite_resend_admin_is_refused_on_a_peer_admin_invite(
    auth_client, user, organization
):
    act_as(user, organization, Level.ADMIN)
    invite = pending_invite(organization, user, Level.ADMIN, "resend-admin")
    with patch("accounts.views.rbac_views.send_invite_email", return_value=True):
        response = auth_client.post(
            INVITE_RESEND_URL, {"invite_id": str(invite.pk)}, format="json"
        )
    assert_rank_forbidden(response)
    invite.refresh_from_db()
    assert invite.level == Level.ADMIN


def test_invite_resend_admin_may_resend_a_member_invite(
    auth_client, user, organization
):
    act_as(user, organization, Level.ADMIN)
    invite = pending_invite(organization, user, Level.MEMBER, "resend-member")
    with patch("accounts.views.rbac_views.send_invite_email", return_value=True):
        response = auth_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.pk), "org_level": Level.VIEWER},
            format="json",
        )
    assert response.status_code == status.HTTP_200_OK, response.data
    invite.refresh_from_db()
    assert invite.level == Level.VIEWER


# --- an Admin's own seat --------------------------------------------------------


def test_ws_members_admin_cannot_make_its_own_seat_owner(
    auth_client, user, organization, workspace
):
    act_as(user, organization, Level.ADMIN)
    set_ws_level(user, workspace, Level.WORKSPACE_ADMIN)
    response = rewrite_ws_role(auth_client, workspace, user, OrganizationRoles.OWNER)
    assert_refused(response)
    kept = seat(user, workspace)
    assert kept.role == OrganizationRoles.WORKSPACE_ADMIN
    assert kept.level == Level.WORKSPACE_ADMIN
    user.refresh_from_db()
    assert user.organization_role == OrganizationRoles.ADMIN
    assert org_row(user, organization).level == Level.ADMIN


@pytest.mark.parametrize(
    "role,code",
    [("Owner", "VALIDATION_ERROR"), ("workspace_admin", "PERMISSION_DENIED")],
    ids=["owner", "workspace-admin"],
)
def test_admin_member_tool_cannot_raise_its_own_seat(
    user, organization, workspace, role, code
):
    act_as(user, organization, Level.ADMIN)
    set_ws_level(user, workspace, Level.WORKSPACE_MEMBER)
    result = add_member(user, organization, workspace, user, role)
    assert result.is_error and result.error_code == code
    kept = seat(user, workspace)
    assert kept.role == OrganizationRoles.WORKSPACE_MEMBER
    assert kept.level == Level.WORKSPACE_MEMBER
    user.refresh_from_db()
    assert user.organization_role == OrganizationRoles.ADMIN
    assert org_row(user, organization).level == Level.ADMIN


def test_admin_invite_tool_cannot_raise_its_own_seat(user, organization, workspace):
    act_as(user, organization, Level.ADMIN)
    set_ws_level(user, workspace, Level.WORKSPACE_VIEWER)
    result = tool_invite(user, organization, workspace, user.email, "Admin")
    assert not result.is_error, result.content
    assert result.data["errors"] == [{"email": user.email, "error": SELF_REFUSAL}]
    assert result.data["results"] == []
    kept = seat(user, workspace)
    assert kept.role == OrganizationRoles.WORKSPACE_VIEWER
    assert kept.level == Level.WORKSPACE_VIEWER
    assert org_row(user, organization).level == Level.ADMIN


# --- POST /accounts/workspaces/<id>/members/, roles outside the known set -------


@pytest.mark.parametrize(
    "role,name",
    [("superuser", "wm-new-superuser"), ("Workspace Owner", "wm-new-label")],
    ids=["superuser", "legacy-label"],
)
def test_ws_members_refuses_an_unknown_role_for_a_new_seat(
    auth_client, organization, workspace, role, name
):
    target = unseated(organization, Level.MEMBER, name)
    response = rewrite_ws_role(auth_client, workspace, target, role)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=workspace
    ).exists()


def test_ws_members_refuses_a_display_label_role_on_an_existing_seat(
    auth_client, organization, workspace
):
    target = person(organization, workspace, Level.MEMBER, "wm-display-label")
    response = rewrite_ws_role(auth_client, workspace, target, "Workspace Admin")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    kept = seat(target, workspace)
    assert kept.role == OrganizationRoles.WORKSPACE_MEMBER
    assert kept.level == Level.WORKSPACE_MEMBER


# --- native tools rank the actor by the live membership -------------------------


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("account_role", ["Owner", "Admin"], ids=["owner", "admin"])
def test_role_tool_refuses_a_live_member_whose_account_says_higher(
    user, organization, workspace, account_role, level
):
    # The account field says Owner or Admin; the live membership says Member.
    act_as(user, organization, Level.MEMBER)
    User.objects.filter(pk=user.pk).update(organization_role=account_role)
    user.refresh_from_db()
    target = person(
        organization, workspace, Level.VIEWER, f"acct-{account_role.lower()}-{level}"
    )
    new_role = "Member" if level == "org" else "workspace_member"
    result = tool_change_role(user, organization, workspace, target, level, new_role)
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert_role_kept(target, workspace, "Viewer", "workspace_viewer")
    assert org_row(target, organization).level == Level.VIEWER


@pytest.mark.parametrize("account_role", ["Owner", "Admin"], ids=["owner", "admin"])
def test_member_tool_refuses_a_live_member_whose_account_says_higher(
    organization, workspace, account_role
):
    actor = person(
        organization, workspace, Level.MEMBER, f"acct-seat-{account_role.lower()}"
    )
    User.objects.filter(pk=actor.pk).update(organization_role=account_role)
    actor.refresh_from_db()
    target = person(
        organization,
        workspace,
        Level.MEMBER,
        f"acct-seat-target-{account_role.lower()}",
    )
    result = add_member(actor, organization, workspace, target, "workspace_viewer")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    kept = seat(target, workspace)
    assert kept.role == OrganizationRoles.WORKSPACE_MEMBER
    assert kept.level == Level.WORKSPACE_MEMBER


@pytest.mark.parametrize("level", LEVELS)
def test_role_tool_lets_a_live_admin_whose_account_says_member_change_a_member(
    user, organization, workspace, level
):
    # The account field says Member; the live membership says Admin.
    act_as(user, organization, Level.ADMIN)
    User.objects.filter(pk=user.pk).update(organization_role="Member")
    user.refresh_from_db()
    target = person(organization, workspace, Level.MEMBER, f"acct-live-admin-{level}")
    new_role = "Viewer" if level == "org" else "workspace_viewer"
    result = tool_change_role(user, organization, workspace, target, level, new_role)
    assert not result.is_error, result.content
    target.refresh_from_db()
    if level == "org":
        assert target.organization_role == "Viewer"
        assert org_row(target, organization).level == Level.VIEWER
    else:
        assert seat(target, workspace).role == "workspace_viewer"
        assert seat(target, workspace).level == Level.WORKSPACE_VIEWER


# --- native tools in a second organization --------------------------------------


@pytest.fixture
def viewer_elsewhere(user):
    """A second organization where the Owner of ``organization`` is a Viewer."""
    second = Organization.objects.create(name="Rank Second Organization")
    second_ws = Workspace.no_workspace_objects.create(
        name="Rank Second Workspace",
        organization=second,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user, organization=second, role="Viewer", level=Level.VIEWER
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=second_ws,
        organization_membership=membership,
        role=Level.to_ws_role(Level.WORKSPACE_VIEWER),
        level=Level.WORKSPACE_VIEWER,
    )
    return second, second_ws


@pytest.mark.parametrize("level", LEVELS)
def test_role_tool_refuses_an_owner_elsewhere_acting_as_a_viewer(
    user, viewer_elsewhere, level
):
    second, second_ws = viewer_elsewhere
    target = person(second, second_ws, Level.MEMBER, f"xo-role-{level}")
    new_role = "Viewer" if level == "org" else "workspace_viewer"
    result = tool_change_role(user, second, second_ws, target, level, new_role)
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert_role_kept(target, second_ws, "Member", "workspace_member")
    assert org_row(target, second).level == Level.MEMBER


def test_member_tool_refuses_an_owner_elsewhere_acting_as_a_viewer(
    user, viewer_elsewhere
):
    second, second_ws = viewer_elsewhere
    target = person(second, second_ws, Level.MEMBER, "xo-seat")
    result = add_member(user, second, second_ws, target, "workspace_viewer")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    kept = seat(target, second_ws)
    assert kept.role == OrganizationRoles.WORKSPACE_MEMBER
    assert kept.level == Level.WORKSPACE_MEMBER


# --- POST /accounts/workspace/invite/, an Admin's own seat ----------------------


@pytest.mark.parametrize(
    "role",
    [OrganizationRoles.ADMIN, OrganizationRoles.WORKSPACE_ADMIN],
    ids=["admin", "workspace-admin"],
)
def test_workspace_invite_admin_cannot_raise_its_own_seat(
    auth_client, user, organization, workspace, role
):
    act_as(user, organization, Level.ADMIN)
    set_ws_level(user, workspace, Level.WORKSPACE_VIEWER)
    response = workspace_invite(auth_client, user, role, workspace)
    assert_refused(response)
    kept = seat(user, workspace)
    assert kept.role == OrganizationRoles.WORKSPACE_VIEWER
    assert kept.level == Level.WORKSPACE_VIEWER
    user.refresh_from_db()
    assert user.organization_role == OrganizationRoles.ADMIN
    assert org_row(user, organization).level == Level.ADMIN


# --- POST /accounts/workspaces/<id>/members/, the live membership caps roles ----


@pytest.mark.parametrize("account_role", ["Owner", "Admin"], ids=["owner", "admin"])
def test_ws_members_caps_a_live_member_whose_account_says_higher(
    auth_client, user, organization, workspace, account_role
):
    # The account field says Owner or Admin; the live membership says Member,
    # with the admin seat of this workspace.
    act_as_workspace_admin(user, organization, workspace)
    user.organization_role = account_role
    user.save(update_fields=["organization_role"])
    target = person(
        organization, workspace, Level.MEMBER, f"wm-acct-{account_role.lower()}"
    )
    response = rewrite_ws_role(auth_client, workspace, target, account_role)
    assert_refused(response)
    kept = seat(target, workspace)
    assert kept.role == OrganizationRoles.WORKSPACE_MEMBER
    assert kept.level == Level.WORKSPACE_MEMBER


# --- REST routes in a second organization ---------------------------------------


@pytest.fixture
def admin_seat_elsewhere(viewer_elsewhere, user):
    """The Viewer of the second organization holds the admin seat of its
    workspace, so the routes below admit it and the rank rule decides."""
    second, second_ws = viewer_elsewhere
    set_ws_level(user, second_ws, Level.WORKSPACE_ADMIN)
    return second, second_ws


def test_ws_members_refuses_an_owner_elsewhere_on_an_admin_seat(
    auth_client, admin_seat_elsewhere
):
    second, second_ws = admin_seat_elsewhere
    target = person(second, second_ws, Level.ADMIN, "xo-wm-admin")
    auth_client.set_workspace(second_ws)
    response = rewrite_ws_role(
        auth_client, second_ws, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert_refused(response)
    kept = seat(target, second_ws)
    assert kept.role == OrganizationRoles.WORKSPACE_ADMIN
    assert kept.level == Level.WORKSPACE_ADMIN


def test_ws_members_caps_an_owner_elsewhere_at_its_viewer_rank(
    auth_client, admin_seat_elsewhere
):
    second, second_ws = admin_seat_elsewhere
    target = person(second, second_ws, Level.MEMBER, "xo-wm-member")
    auth_client.set_workspace(second_ws)
    response = rewrite_ws_role(auth_client, second_ws, target, OrganizationRoles.OWNER)
    assert_refused(response)
    kept = seat(target, second_ws)
    assert kept.role == OrganizationRoles.WORKSPACE_MEMBER
    assert kept.level == Level.WORKSPACE_MEMBER


def test_ws_role_update_refuses_an_owner_elsewhere_on_an_admin(
    auth_client, admin_seat_elsewhere
):
    second, second_ws = admin_seat_elsewhere
    target = person(
        second, second_ws, Level.ADMIN, "xo-ru-admin", Level.WORKSPACE_MEMBER
    )
    auth_client.set_workspace(second_ws)
    response = rest_change_role(
        auth_client, target, OrganizationRoles.WORKSPACE_VIEWER, second_ws
    )
    assert_refused(response)
    kept = seat(target, second_ws)
    assert kept.role == OrganizationRoles.WORKSPACE_MEMBER
    assert kept.level == Level.WORKSPACE_MEMBER
    assert org_row(target, second).level == Level.ADMIN


# --- POST /accounts/update-user/, organization roles ----------------------------


def update_user_role(client, member, role):
    return client.post(
        UPDATE_USER_URL,
        {"user_id": str(member.pk), "organization_role": role},
        format="json",
    )


@pytest.mark.parametrize("level", [Level.ADMIN, Level.MEMBER], ids=["admin", "member"])
def test_update_user_refuses_self_promotion_by_stale_row_role_text(
    auth_client, user, organization, workspace, level
):
    # An older write lowered the level and left the row's role text at Owner.
    act_as(user, organization, level)
    OrganizationMembership._base_manager.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.OWNER)
    response = update_user_role(auth_client, user, OrganizationRoles.OWNER)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert org_row(user, organization).level == level
    user.refresh_from_db()
    assert user.organization_role == Level.LEVEL_TO_ORG_STRING[level]


def test_update_user_demotion_moves_the_row_role_text_with_the_level(
    auth_client, user, organization, workspace
):
    second = person(organization, workspace, Level.OWNER, "uu-second-owner")
    response = update_user_role(auth_client, second, OrganizationRoles.MEMBER)
    assert response.status_code == status.HTTP_200_OK, response.data
    row = org_row(second, organization)
    assert (row.level, row.role) == (Level.MEMBER, OrganizationRoles.MEMBER)
    second.refresh_from_db()
    assert second.organization_role == OrganizationRoles.MEMBER
    assert seat(second, workspace).level == Level.WORKSPACE_MEMBER

    # The demoted person cannot raise itself back to Owner.
    auth_client.force_authenticate(user=second)
    response = update_user_role(auth_client, second, OrganizationRoles.OWNER)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    row = org_row(second, organization)
    assert (row.level, row.role) == (Level.MEMBER, OrganizationRoles.MEMBER)


@pytest.mark.parametrize(
    "role",
    ["workspace_admin", "workspace_viewer"],
    ids=["workspace-admin", "workspace-viewer"],
)
def test_update_user_refuses_a_workspace_role_as_an_organization_role(
    auth_client, organization, workspace, role
):
    target = person(organization, workspace, Level.MEMBER, f"uu-{role}")
    response = update_user_role(auth_client, target, role)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.MEMBER
    row = org_row(target, organization)
    assert (row.level, row.role) == (Level.MEMBER, OrganizationRoles.MEMBER)


# --- add_workspace_member tool, new seats -----------------------------------------


@pytest.mark.parametrize(
    "seated,whom",
    [(False, "peer"), (False, "self"), (True, "peer")],
    ids=["unseated-peer", "unseated-self", "member-seat-peer"],
)
def test_member_tool_without_an_admin_seat_cannot_create_a_seat(
    organization, workspace, seated, whom
):
    name = f"new-seat-{'seated' if seated else 'unseated'}-{whom}"
    if seated:
        actor = person(organization, workspace, Level.MEMBER, name)
    else:
        actor = unseated(organization, Level.MEMBER, name)
    target = (
        actor if whom == "self" else unseated(organization, Level.MEMBER, f"{name}-t")
    )
    result = add_member(actor, organization, workspace, target, "workspace_member")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=workspace
    ).exists()


def test_admin_member_tool_cannot_create_a_seat_for_a_peer_admin(
    user, organization, other_workspace
):
    act_as(user, organization, Level.ADMIN)
    peer = unseated(organization, Level.ADMIN, "new-seat-peer-admin")
    result = add_member(user, organization, other_workspace, peer, "workspace_viewer")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert result.content == RANK_REFUSAL
    assert not WorkspaceMembership._base_manager.filter(
        user=peer, workspace=other_workspace
    ).exists()


def test_workspace_admin_member_tool_may_create_a_seat_below_it(
    organization, workspace
):
    actor = person(
        organization,
        workspace,
        Level.MEMBER,
        "new-seat-ws-admin",
        Level.WORKSPACE_ADMIN,
    )
    target = unseated(organization, Level.VIEWER, "new-seat-ws-admin-t")
    result = add_member(actor, organization, workspace, target, "workspace_member")
    assert not result.is_error, result.content
    created = seat(target, workspace)
    assert (created.role, created.level) == ("workspace_member", Level.WORKSPACE_MEMBER)


@pytest.mark.parametrize("account_role", ["Viewer", None], ids=["viewer", "none"])
def test_member_tool_lets_a_live_admin_whose_account_says_lower_change_a_member_seat(
    user, organization, workspace, account_role
):
    # The account field says Viewer or nothing; the live membership says Admin.
    act_as(user, organization, Level.ADMIN)
    User.objects.filter(pk=user.pk).update(organization_role=account_role)
    user.refresh_from_db()
    target = person(organization, workspace, Level.MEMBER, f"acct-low-{account_role}")
    result = add_member(user, organization, workspace, target, "workspace_viewer")
    assert not result.is_error, result.content
    changed = seat(target, workspace)
    assert (changed.role, changed.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)


# --- invite_users tool, new seats and the inviter's own email --------------------


def test_member_invite_seats_nobody_in_a_workspace_it_has_no_seat_in(
    organization, workspace, other_workspace
):
    inviter = person(organization, workspace, Level.MEMBER, "inv-outside")
    email = f"rank-inv-outside-{uuid.uuid4().hex[:6]}@futureagi.com"
    result = run_tool(
        "invite_users",
        inviter,
        organization,
        workspace,
        {
            "emails": [email, inviter.email],
            "role": "workspace_member",
            "workspace_ids": [str(other_workspace.pk)],
        },
    )
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert not User.objects.filter(email=email).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=inviter, workspace=other_workspace
    ).exists()


def test_member_invite_cannot_seat_above_its_own_seat(organization, workspace):
    inviter = person(
        organization, workspace, Level.MEMBER, "inv-viewer-seat", Level.WORKSPACE_VIEWER
    )
    email = f"rank-inv-above-{uuid.uuid4().hex[:6]}@futureagi.com"
    result = tool_invite(inviter, organization, workspace, email, "workspace_member")
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert not User.objects.filter(email=email).exists()


def test_admin_invite_tool_cannot_seat_itself_in_another_workspace(
    user, organization, workspace, other_workspace
):
    act_as(user, organization, Level.ADMIN)
    result = run_tool(
        "invite_users",
        user,
        organization,
        workspace,
        {
            "emails": [user.email],
            "role": "workspace_member",
            "workspace_ids": [str(other_workspace.pk)],
        },
    )
    assert not result.is_error, result.content
    assert result.data["errors"] == [{"email": user.email, "error": SELF_REFUSAL}]
    assert result.data["results"] == []
    assert not WorkspaceMembership._base_manager.filter(
        user=user, workspace=other_workspace
    ).exists()


# --- a seat's live level, not its role text, admits a workspace admin ------------


def act_as_stale_workspace_admin(user, organization, workspace):
    """An organization Member whose seat here reads workspace_admin while its
    live level is Member."""
    act_as(user, organization, Level.MEMBER)
    WorkspaceMembership._base_manager.filter(user=user, workspace=workspace).update(
        level=Level.WORKSPACE_MEMBER, role=OrganizationRoles.WORKSPACE_ADMIN
    )
    stale = seat(user, workspace)
    assert (stale.role, stale.level) == ("workspace_admin", Level.WORKSPACE_MEMBER)
    assert org_row(user, organization).level == Level.MEMBER


def assert_unseated(member, workspace):
    assert not WorkspaceMembership._base_manager.filter(
        user=member, workspace=workspace
    ).exists()


def test_workspace_invite_refuses_a_new_email_from_a_seat_whose_text_outranks_its_level(
    auth_client, user, organization, workspace
):
    act_as_stale_workspace_admin(user, organization, workspace)
    email = f"rank-stale-new-{uuid.uuid4().hex[:6]}@futureagi.com"
    with patch("accounts.views.workspace_management.email_helper") as sent:
        response = auth_client.post(
            WORKSPACE_INVITE_URL,
            {
                "emails": [email],
                "role": OrganizationRoles.WORKSPACE_ADMIN,
                "workspace_ids": [str(workspace.pk)],
            },
            format="json",
        )
    assert_refused(response)
    sent.assert_not_called()
    assert not User.objects.filter(email=email).exists()


@pytest.mark.parametrize(
    "role",
    ["workspace_admin", "workspace_viewer"],
    ids=["workspace-admin", "workspace-viewer"],
)
def test_workspace_invite_refuses_a_seat_from_a_seat_whose_text_outranks_its_level(
    auth_client, user, organization, workspace, role
):
    act_as_stale_workspace_admin(user, organization, workspace)
    target = unseated(organization, Level.MEMBER, f"stale-wi-{role}")
    response = workspace_invite(auth_client, target, role, workspace)
    assert_refused(response)
    assert_unseated(target, workspace)


def test_ws_members_refuses_an_actor_whose_seat_text_outranks_its_level(
    auth_client, user, organization, workspace
):
    act_as_stale_workspace_admin(user, organization, workspace)
    target = unseated(organization, Level.MEMBER, "stale-wm-seatless")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert_refused(response)
    assert_unseated(target, workspace)


def test_workspace_invite_live_workspace_admin_may_seat_a_member(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = unseated(organization, Level.MEMBER, "live-wi-seatless")
    response = workspace_invite(
        auth_client, target, OrganizationRoles.WORKSPACE_MEMBER, workspace
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    created = seat(target, workspace)
    assert created.role == OrganizationRoles.WORKSPACE_MEMBER
    assert created.level_or_legacy == Level.WORKSPACE_MEMBER


def test_ws_members_live_workspace_admin_may_seat_a_member(
    auth_client, user, organization, workspace
):
    act_as_workspace_admin(user, organization, workspace)
    target = unseated(organization, Level.MEMBER, "live-wm-seatless")
    response = rewrite_ws_role(
        auth_client, workspace, target, OrganizationRoles.WORKSPACE_VIEWER
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    created = seat(target, workspace)
    assert created.role == OrganizationRoles.WORKSPACE_VIEWER
    assert created.level_or_legacy == Level.WORKSPACE_VIEWER


@pytest.mark.parametrize(
    "role",
    ["Admin", "Owner"],
    ids=["admin", "owner"],
)
def test_workspace_invite_live_workspace_admin_cannot_grant_above_its_level(
    auth_client, user, organization, workspace, role
):
    act_as_workspace_admin(user, organization, workspace)
    target = unseated(organization, Level.MEMBER, f"live-wi-above-{role}")
    response = workspace_invite(auth_client, target, role, workspace)
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert_unseated(target, workspace)
    assert org_row(target, organization).level == Level.MEMBER


# --- organization Owner/Admin write gates rank the live membership level ----------

ROW_TEXT_CASES = pytest.mark.parametrize(
    "level,text,admitted",
    [
        (Level.MEMBER, OrganizationRoles.ADMIN, False),
        (Level.ADMIN, OrganizationRoles.MEMBER, True),
    ],
    ids=["text-admin-level-member", "text-member-level-admin"],
)


def set_org_row_text(member, organization, level, text):
    """The live membership ranks ``level`` while its role text reads ``text``."""
    act_as(member, organization, level)
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).update(role=text)
    row = org_row(member, organization)
    assert (row.level, row.role, row.is_active) == (level, text, True)


@ROW_TEXT_CASES
def test_org_update_ranks_the_actor_by_the_live_level(
    auth_client, user, organization, workspace, level, text, admitted
):
    set_org_row_text(user, organization, level, text)
    before = organization.name
    response = auth_client.patch(
        "/accounts/organizations/update/", {"name": "Renamed Org"}, format="json"
    )
    organization.refresh_from_db()
    if admitted:
        assert response.status_code == status.HTTP_200_OK, response.data
        assert organization.name == "Renamed Org"
    else:
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        assert organization.name == before


@ROW_TEXT_CASES
def test_endpoint_origin_ranks_the_actor_by_the_live_level(
    user, organization, level, text, admitted
):
    set_org_row_text(user, organization, level, text)
    request = SimpleNamespace(user=user, organization=organization)
    expected = organization if admitted else None
    assert EndpointOriginView()._admin(request) == expected


@ROW_TEXT_CASES
def test_score_edit_ranks_the_actor_by_the_live_level(
    user, organization, level, text, admitted
):
    set_org_row_text(user, organization, level, text)
    request = SimpleNamespace(user=user, organization=organization)
    score = SimpleNamespace(annotator_id=uuid.uuid4())
    assert ScoreViewSet()._can_mutate_score(request, score) is admitted


@ROW_TEXT_CASES
def test_score_delete_ranks_the_actor_by_the_live_level(
    user, organization, level, text, admitted
):
    set_org_row_text(user, organization, level, text)
    score = SimpleNamespace(
        annotator_id=uuid.uuid4(), deleted=False, deleted_at=None, save=MagicMock()
    )
    view = ScoreViewSet()
    view.get_queryset = lambda: SimpleNamespace(get=lambda pk: score)
    request = SimpleNamespace(user=user, organization=organization)
    # Loading the URLconf wraps view handlers in the dataset ACL boundary
    # (secure_dataset_routes). That check runs first on a real request; call
    # the handler itself so this test sees only the role gate, in any order.
    destroy = inspect.unwrap(ScoreViewSet.destroy)
    response = destroy(view, request, pk=uuid.uuid4())
    if admitted:
        assert response.status_code == status.HTTP_200_OK, response.data
        assert score.deleted is True
        score.save.assert_called_once()
    else:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert score.deleted is False
        score.save.assert_not_called()
