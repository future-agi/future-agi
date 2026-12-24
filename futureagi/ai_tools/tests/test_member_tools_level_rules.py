"""Level checks for assistant member management tools."""

from accounts.models.organization_invite import InviteStatus
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.organization_access import (
    can_manage_member,
    target_membership_level,
)
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.test_user_tools import (
    _acting_context,
    _member_in_the_organization,
    _never_activated_invitee,
    _pending_invite_for,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _pending_admin_invitee(tool_context):
    """Create a pending-invite user whose inactive membership row is Admin."""
    target = _never_activated_invitee(tool_context)
    OrganizationMembership.no_workspace_objects.filter(
        user=target, organization=tool_context.organization
    ).update(role="Admin", level=Level.ADMIN, is_active=False)
    invite = _pending_invite_for(
        tool_context,
        target,
        level=Level.ADMIN,
        seats=[(tool_context.workspace, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )
    return target, invite


def test_admin_cannot_change_role_of_pending_invite_admin(tool_context):
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target, invite = _pending_admin_invitee(tool_context)

    result = run_tool(
        "update_user_role",
        {"user_id": str(target.id), "new_role": "Member", "level": "org"},
        actor,
    )

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=tool_context.organization
    )
    assert (membership.level, membership.role, membership.is_active) == (
        Level.ADMIN,
        "Admin",
        False,
    )
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert invite.level == Level.ADMIN


def test_owner_updates_pending_invite_admin_and_reports_previous_role(tool_context):
    target, invite = _pending_admin_invitee(tool_context)

    result = run_tool(
        "update_user_role",
        {"user_id": str(target.id), "new_role": "Member", "level": "org"},
        tool_context,
    )

    assert not result.is_error, result.content
    assert result.data["old_role"] == "Admin"
    assert result.data["new_role"] == "Member"
    invite.refresh_from_db()
    assert invite.level == Level.MEMBER


def test_admin_cannot_remove_another_admin(tool_context):
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )

    result = run_tool("remove_user", {"user_id": str(target.id)}, actor)

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=tool_context.organization
    )
    assert membership.is_active is True


def test_admin_cannot_deactivate_another_admin(tool_context):
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )

    result = run_tool("deactivate_user", {"user_id": str(target.id)}, actor)

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    target.refresh_from_db()
    assert target.is_active is True
    membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=tool_context.organization
    )
    assert membership.is_active is True


def test_target_membership_level_and_can_manage_member_helpers(tool_context):
    org = tool_context.organization
    owner = tool_context.user
    admin = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    ).user
    member = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    pending_admin, _ = _pending_admin_invitee(tool_context)

    assert target_membership_level(None, org) == 0
    assert target_membership_level(pending_admin, org) == Level.ADMIN
    assert can_manage_member(owner, owner, org) is True
    assert can_manage_member(owner, pending_admin, org) is True
    assert can_manage_member(admin, pending_admin, org) is False
    assert can_manage_member(admin, member, org) is True
    assert can_manage_member(member, member, org) is False
