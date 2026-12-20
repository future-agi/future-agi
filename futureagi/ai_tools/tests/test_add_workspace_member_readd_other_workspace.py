import uuid

from django.utils import timezone

from ai_tools.tests.conftest import run_tool


def _workspace(tool_context, label):
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name=f"{label} {uuid.uuid4().hex[:6]}",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


def test_an_admin_re_adds_a_removed_member_from_another_workspace(tool_context):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from ai_tools.base import ToolContext
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    organization = tool_context.organization
    ws_a = _workspace(tool_context, "Selected")
    ws_b = _workspace(tool_context, "Target")

    admin = _make_workspace_user(
        organization,
        ws_a,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="readd-admin",
    )
    member = _make_workspace_user(
        organization,
        ws_a,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="readd-member",
    )
    org_membership = OrganizationMembership.no_workspace_objects.get(
        user=member, organization=organization
    )
    seat_b = WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_b,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_membership,
        is_active=True,
    )
    seat_a = WorkspaceMembership.no_workspace_objects.get(user=member, workspace=ws_a)

    # Removal from B soft-deletes the row and keeps the unique pair occupied.
    WorkspaceMembership._base_manager.filter(pk=seat_b.pk).update(
        deleted=True, deleted_at=timezone.now(), is_active=False
    )

    # The chat workspace is the non-default A, not the target B. The admin's own
    # sign-in, not a session support started, as the member tools require.
    context = ToolContext(
        user=admin, organization=organization, workspace=ws_a, support_session=False
    )
    result = run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(ws_b.id),
            "user_id": str(member.id),
            "role": "workspace_member",
        },
        context,
    )

    assert not result.is_error, result.content
    assert result.data["action"] == "re-added"
    seats_b = list(
        WorkspaceMembership._base_manager.filter(user=member, workspace=ws_b)
    )
    assert [seat.pk for seat in seats_b] == [seat_b.pk]
    assert seats_b[0].deleted is False
    assert seats_b[0].deleted_at is None
    assert seats_b[0].is_active is True
    assert seats_b[0].invited_by_id == admin.id

    untouched_a = WorkspaceMembership._base_manager.get(pk=seat_a.pk)
    assert untouched_a.deleted is False
    assert untouched_a.is_active is True
    assert untouched_a.role == seat_a.role
    assert untouched_a.level == seat_a.level
