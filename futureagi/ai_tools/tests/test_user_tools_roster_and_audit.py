"""The workspace roster tool is for admins of the listed workspace, and the
role and removal tools record their changes in the organization audit trail, as
the Members page does."""

from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.test_user_tools import (
    _acting_context,
    _member_in_the_organization,
    _member_with_an_admin_seat,
)


def _other_workspace(tool_context):
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name="Roster Other Workspace",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


def test_a_workspace_member_cannot_list_the_roster(tool_context):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )

    result = run_tool("list_workspace_members", {}, actor)

    assert result.is_error
    assert result.error_code == "PERMISSION_DENIED"
    assert not result.data


def test_a_workspace_admin_can_list_their_workspace_roster(tool_context):
    seat_admin = _member_with_an_admin_seat(tool_context)
    actor = ToolContext(
        user=seat_admin,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        support_session=False,
    )

    result = run_tool("list_workspace_members", {}, actor)

    assert not result.is_error, result.content
    assert result.data["workspace_id"] == str(tool_context.workspace.id)


def test_a_workspace_admin_cannot_list_another_workspace_roster(tool_context):
    seat_admin = _member_with_an_admin_seat(tool_context)
    actor = ToolContext(
        user=seat_admin,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        support_session=False,
    )
    other = _other_workspace(tool_context)

    result = run_tool("list_workspace_members", {"workspace_id": str(other.id)}, actor)

    assert result.is_error
    assert result.error_code == "PERMISSION_DENIED"


def test_an_organization_admin_can_list_any_workspace_roster(tool_context):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    other = _other_workspace(tool_context)

    result = run_tool("list_workspace_members", {"workspace_id": str(other.id)}, actor)

    assert not result.is_error, result.content
    assert result.data["workspace_id"] == str(other.id)


def _audit_rows(org, target, action):
    from accounts.models.audit_log import AuditLog

    return list(
        AuditLog.objects.filter(organization=org, action=action, target_id=target.id)
    )


def test_an_org_role_change_is_audited(tool_context):
    target = _member_in_the_organization(tool_context)

    result = run_tool(
        "update_user_role",
        {"user_id": str(target.id), "new_role": "Admin", "level": "org"},
        tool_context,
    )

    assert not result.is_error, result.content
    rows = _audit_rows(tool_context.organization, target, "member.role_updated")
    assert len(rows) == 1
    assert rows[0].actor_id == tool_context.user.id
    assert rows[0].scope == "organization"
    assert rows[0].changes


def test_a_workspace_role_change_is_audited(tool_context):
    target = _member_in_the_organization(tool_context)

    result = run_tool(
        "update_user_role",
        {
            "user_id": str(target.id),
            "new_role": "workspace_viewer",
            "level": "workspace",
            "workspace_id": str(tool_context.workspace.id),
        },
        tool_context,
    )

    assert not result.is_error, result.content
    rows = _audit_rows(tool_context.organization, target, "member.role_updated")
    assert len(rows) == 1
    assert rows[0].actor_id == tool_context.user.id
    assert "ws_level" in rows[0].changes


def test_a_refused_role_change_is_not_audited(tool_context):
    target = _member_in_the_organization(tool_context)

    result = run_tool(
        "update_user_role",
        {"user_id": str(target.id), "new_role": "Bogus", "level": "org"},
        tool_context,
    )

    assert result.is_error
    assert _audit_rows(tool_context.organization, target, "member.role_updated") == []


def test_a_removal_is_audited(tool_context):
    target = _member_in_the_organization(tool_context)

    result = run_tool("remove_user", {"user_id": str(target.id)}, tool_context)

    assert not result.is_error, result.content
    rows = _audit_rows(tool_context.organization, target, "member.removed")
    assert len(rows) == 1
    assert rows[0].actor_id == tool_context.user.id
    assert rows[0].scope == "organization"
    assert "level" in rows[0].changes


def test_a_refused_removal_is_not_audited(tool_context):
    me = tool_context.user
    result = run_tool("remove_user", {"user_id": str(me.id)}, tool_context)

    assert result.is_error
    assert _audit_rows(tool_context.organization, me, "member.removed") == []
