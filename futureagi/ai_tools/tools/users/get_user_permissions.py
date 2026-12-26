from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class GetUserPermissionsInput(PydanticBaseModel):
    user_id: UUID | None = Field(
        default=None,
        description="UUID of the user to check. Defaults to the current user.",
    )
    workspace_id: UUID | None = Field(
        default=None,
        description="Workspace UUID to check permissions for. Defaults to the current workspace.",
    )


@register_tool
class GetUserPermissionsTool(BaseTool):
    name = "get_user_permissions"
    description = (
        "Checks a user's permissions for a specific workspace. Shows whether they "
        "can read, write, and their workspace role. Defaults to the current user "
        "and current workspace if not specified."
    )
    category = "users"
    input_model = GetUserPermissionsInput

    def execute(
        self, params: GetUserPermissionsInput, context: ToolContext
    ) -> ToolResult:

        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from ai_tools.tools.users._membership import (
            has_org_admin_access,
            org_member_user_ids,
            refuse_support_session,
            resolve_target_workspace,
            roster_access_denied,
        )
        from tfc.constants.levels import Level
        from tfc.permissions.utils import get_effective_workspace_level

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        actor = context.user
        if actor is None or org is None:
            return roster_access_denied()

        is_org_admin = has_org_admin_access(context)
        workspace, ws_error = resolve_target_workspace(
            context, params.workspace_id, is_org_admin=is_org_admin
        )
        if ws_error is not None:
            return ws_error

        if not is_org_admin:
            effective_level = get_effective_workspace_level(
                actor, workspace.id, organization=org
            )
            if effective_level is None:
                return roster_access_denied()
            if (
                params.user_id is not None
                and params.user_id != actor.id
                and effective_level < Level.WORKSPACE_ADMIN
            ):
                return roster_access_denied()

        # Determine target user: a current member of the organization, as
        # User.get_membership_level. Callers below org Admin may only inspect
        # targets actively seated in the resolved workspace.
        if params.user_id is None or params.user_id == actor.id:
            target_user = actor
        else:
            org_member_ids = org_member_user_ids(org)
            if not is_org_admin:
                seated_in_workspace = WorkspaceMembership.no_workspace_objects.filter(
                    workspace=workspace,
                    workspace__organization=org,
                    is_active=True,
                    user_id=params.user_id,
                    user_id__in=org_member_ids,
                ).exists()
                if not seated_in_workspace:
                    return roster_access_denied()
            members = User.objects.filter(id__in=org_member_ids)
            try:
                target_user = members.get(id=params.user_id)
            except User.DoesNotExist:
                if is_org_admin:
                    return ToolResult.not_found("User", str(params.user_id))
                return roster_access_denied()

        # Check permissions
        can_access = target_user.can_access_workspace(workspace)
        can_read = target_user.can_read_from_workspace(workspace)
        can_write = target_user.can_write_to_workspace(workspace)
        workspace_role = target_user.get_workspace_role(workspace)
        org_role = target_user.get_organization_role(org)
        has_global_access = target_user.has_global_workspace_access(org)

        workspace_name = workspace.display_name or workspace.name

        info = key_value_block(
            [
                ("User", f"{target_user.name} ({target_user.email})"),
                ("Organization Role", org_role or "—"),
                ("Workspace", f"{workspace_name} (`{workspace.id}`)"),
                ("Workspace Role", workspace_role or "—"),
                ("Global Workspace Access", "Yes" if has_global_access else "No"),
                ("Can Access Workspace", "Yes" if can_access else "No"),
                ("Can Read", "Yes" if can_read else "No"),
                ("Can Write", "Yes" if can_write else "No"),
            ]
        )

        content = section("User Permissions", info)

        return ToolResult(
            content=content,
            data={
                "user_id": str(target_user.id),
                "user_email": target_user.email,
                "workspace_id": str(workspace.id),
                "workspace_name": workspace_name,
                "organization_role": org_role,
                "workspace_role": workspace_role,
                "has_global_access": has_global_access,
                "can_access": can_access,
                "can_read": can_read,
                "can_write": can_write,
            },
        )
