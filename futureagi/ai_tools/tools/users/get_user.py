from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import (
    format_datetime,
    format_status,
    key_value_block,
    markdown_table,
    section,
)
from ai_tools.registry import register_tool


class GetUserInput(PydanticBaseModel):
    user_id: UUID = Field(description="UUID of the user to retrieve")


@register_tool
class GetUserTool(BaseTool):
    name = "get_user"
    description = (
        "Gets detailed profile for a specific user, including email, name, role, "
        "organization memberships, workspace memberships, active status, and creation date."
    )
    category = "users"
    input_model = GetUserInput

    def execute(self, params: GetUserInput, context: ToolContext) -> ToolResult:

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from ai_tools.tools.users._membership import (
            has_org_admin_access,
            has_org_membership,
            org_member_user_ids,
            refuse_support_session,
            roster_access_denied,
        )

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        actor = context.user
        if actor is None or org is None:
            return roster_access_denied()

        if params.user_id == actor.id:
            if not has_org_membership(context):
                return roster_access_denied()
        elif not has_org_admin_access(context):
            return roster_access_denied()

        org_member_ids = org_member_user_ids(org)

        # Only a current member of the organization, as User.get_membership_level.
        try:
            user = User.objects.filter(id__in=org_member_ids).get(id=params.user_id)
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        # The membership of this organization only; None for a legacy member.
        org_membership = (
            OrganizationMembership.no_workspace_objects.filter(
                user=user, organization=org, is_active=True
            )
            .select_related("organization", "invited_by")
            .first()
        )
        org_role = user.get_organization_role(org)
        inviter = org_membership.invited_by if org_membership is not None else None
        # A legacy invitation cannot belong to a home organization founded
        # after the account was created, even if the original inviter joins it.
        if (
            inviter is None
            and user.organization_id == org.id
            and user.invited_by_id is not None
            and org.created_at <= user.created_at
            and not OrganizationMembership.all_objects.filter(
                user=user,
                invited_by_id=user.invited_by_id,
            )
            .exclude(organization=org)
            .exists()
        ):
            inviter = user.invited_by
        if (
            inviter is not None
            and not User.objects.filter(id__in=org_member_ids, id=inviter.id).exists()
        ):
            inviter = None

        # Build profile info
        status = "active" if user.is_active else "inactive"
        info = key_value_block(
            [
                ("User ID", f"`{user.id}`"),
                ("Email", user.email),
                ("Name", user.name or "—"),
                ("Organization Role", org_role or "—"),
                ("Status", format_status(status)),
                ("Staff", "Yes" if user.is_staff else "No"),
                ("Last Login", format_datetime(user.last_login)),
                ("Created", format_datetime(user.created_at)),
                (
                    "Invited By",
                    inviter.email if inviter else "—",
                ),
            ]
        )

        content = section("User Profile", info)

        # Workspace memberships, read only from the caller's organization. A
        # workspace row counts only for a member of the organization, as in
        # User.get_membership_level.
        ws_memberships = WorkspaceMembership.no_workspace_objects.filter(
            user=user,
            is_active=True,
            workspace__organization=context.organization,
            user_id__in=org_member_ids,
        ).select_related("workspace")

        ws_rows = []
        ws_data = []
        for wm in ws_memberships:
            workspace_name = wm.workspace.display_name or wm.workspace.name
            ws_rows.append(
                [
                    f"`{str(wm.workspace.id)}`",
                    workspace_name,
                    wm.role or "—",
                    format_datetime(wm.created_at),
                ]
            )
            ws_data.append(
                {
                    "workspace_id": str(wm.workspace.id),
                    "workspace_name": workspace_name,
                    "role": wm.role,
                }
            )

        if ws_rows:
            ws_table = markdown_table(["ID", "Workspace", "Role", "Joined"], ws_rows)
            content += "\n\n" + section(
                f"Workspace Memberships ({len(ws_rows)})", ws_table
            )

        # Organization membership, limited to the caller's organization. Other
        # organizations the user belongs to are not shown here.
        org_memberships = [org_membership] if org_membership else []
        org_rows = []
        org_data = []
        for om in org_memberships:
            org_rows.append(
                [
                    f"`{str(om.organization.id)}`",
                    om.organization.display_name or om.organization.name,
                    om.role or "—",
                    format_datetime(om.joined_at),
                ]
            )
            org_data.append(
                {
                    "organization_id": str(om.organization.id),
                    "organization_name": om.organization.name,
                    "role": om.role,
                }
            )

        if org_rows:
            org_table = markdown_table(
                ["ID", "Organization", "Role", "Joined"], org_rows
            )
            content += "\n\n" + section(
                f"Organization Memberships ({len(org_rows)})", org_table
            )

        return ToolResult(
            content=content,
            data={
                "user": {
                    "id": str(user.id),
                    "email": user.email,
                    "name": user.name,
                    "organization_role": org_role,
                    "is_active": user.is_active,
                    "is_staff": user.is_staff,
                    "last_login": str(user.last_login) if user.last_login else None,
                    "created_at": str(user.created_at),
                    "workspace_memberships": ws_data,
                    "organization_memberships": org_data,
                },
            },
        )
