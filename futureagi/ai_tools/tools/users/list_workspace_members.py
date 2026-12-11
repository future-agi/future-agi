from typing import Optional
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import (
    format_datetime,
    format_uuid,
    markdown_table,
    section,
)
from ai_tools.registry import register_tool


class ListWorkspaceMembersInput(PydanticBaseModel):
    workspace_id: Optional[UUID] = Field(
        default=None,
        description="Workspace UUID. Defaults to the current workspace.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Max results to return")
    offset: int = Field(default=0, ge=0, description="Offset for pagination")


@register_tool
class ListWorkspaceMembersTool(BaseTool):
    name = "list_workspace_members"
    description = (
        "Lists all members in a specific workspace, showing their email, name, "
        "workspace role, and when they joined. Defaults to the current workspace."
    )
    category = "users"
    input_model = ListWorkspaceMembersInput

    def execute(
        self, params: ListWorkspaceMembersInput, context: ToolContext
    ) -> ToolResult:

        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from accounts.services.organization_access import is_organization_admin
        from ai_tools.tools.users._membership import (
            org_member_user_ids,
            refuse_support_session,
            workspace_roster_denied,
        )
        from tfc.constants.levels import Level
        from tfc.permissions.utils import get_effective_workspace_level

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        if context.user is None or org is None:
            return workspace_roster_denied()

        is_org_admin = is_organization_admin(context.user, org)

        # Determine target workspace
        if params.workspace_id:
            workspace = Workspace.objects.filter(
                id=params.workspace_id,
                organization=org,
                is_active=True,
            ).first()
            if workspace is None:
                if is_org_admin:
                    return ToolResult.not_found("Workspace", str(params.workspace_id))
                return workspace_roster_denied()
        else:
            workspace = context.workspace
            if workspace is None:
                return workspace_roster_denied()

        # The roster is for an active Organization Admin or an effective
        # Workspace Admin of the workspace being listed.
        if not is_org_admin:
            effective_level = get_effective_workspace_level(
                context.user, workspace.id, organization=org
            )
            if effective_level is None or effective_level < Level.WORKSPACE_ADMIN:
                return workspace_roster_denied()

        # A workspace row counts only for a member of the workspace's
        # organization, as in User.get_membership_level.
        org_member_ids = org_member_user_ids(workspace.organization_id)

        # Query memberships
        qs = (
            WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace,
                is_active=True,
                user_id__in=org_member_ids,
            )
            .select_related("user", "invited_by")
            .order_by("-created_at")
        )

        total = qs.count()
        memberships = list(qs[params.offset : params.offset + params.limit])

        # An inviter is shown only when they are a member of the organization
        # too, as in get_user.
        inviter_ids = {m.invited_by_id for m in memberships if m.invited_by_id}
        member_inviter_ids = set(
            User.objects.filter(id__in=org_member_ids)
            .filter(id__in=inviter_ids)
            .values_list("id", flat=True)
        )

        rows = []
        data_list = []
        for m in memberships:
            inviter = m.invited_by
            invited_by = (
                inviter.email
                if inviter is not None and m.invited_by_id in member_inviter_ids
                else "—"
            )
            rows.append(
                [
                    format_uuid(m.user.id),
                    m.user.email,
                    m.user.name or "—",
                    m.role or "—",
                    invited_by,
                    format_datetime(m.created_at),
                ]
            )
            data_list.append(
                {
                    "user_id": str(m.user.id),
                    "email": m.user.email,
                    "name": m.user.name,
                    "role": m.role,
                    "invited_by": invited_by,
                }
            )

        table = markdown_table(
            ["ID", "Email", "Name", "Role", "Invited By", "Joined"], rows
        )

        content = section(
            f"Workspace Members ({total})",
            f"Workspace: **{workspace.name}** (`{workspace.id}`)\n\n"
            f"Showing {len(rows)} of {total}\n\n{table}",
        )

        if total > params.offset + params.limit:
            content += (
                f"\n\n_Use offset={params.offset + params.limit} to see more results._"
            )

        return ToolResult(
            content=content,
            data={
                "workspace_id": str(workspace.id),
                "workspace_name": workspace.name,
                "members": data_list,
                "total": total,
            },
        )
