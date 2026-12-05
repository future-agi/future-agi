from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import format_role, key_value_block, section
from ai_tools.registry import register_tool
from ai_tools.tools.users._workspace_lookup import find_workspace


class AddWorkspaceMemberInput(PydanticBaseModel):
    workspace_id: UUID | None = Field(
        default=None,
        description=(
            "UUID of the workspace to add the member to. Give this or "
            "workspace_name; with neither, the current workspace is used."
        ),
    )
    workspace_name: str | None = Field(
        default=None,
        description=(
            "Name of the workspace in this organization, as the person typed "
            "it (case is ignored). Used instead of workspace_id."
        ),
    )
    user_id: UUID = Field(description="UUID of the user to add")
    role: str = Field(
        default="workspace_member",
        description="Role to assign: workspace_admin, workspace_member, or workspace_viewer",
    )


@register_tool
class AddWorkspaceMemberTool(BaseTool):
    name = "add_workspace_member"
    description = (
        "Adds an existing organization user to a workspace with a specified role. "
        "If the user is already a member, their role is updated. Requires admin "
        "permissions. Name the workspace by workspace_id or workspace_name; with "
        "neither, the current workspace is used."
    )
    category = "users"
    input_model = AddWorkspaceMemberInput
    grants_access = True
    # The content names people by email (display names are written by
    # members) and the workspace by id, never by name. A previous role is
    # shown only if it is a known role value.
    first_party_output = True

    def execute(
        self, params: AddWorkspaceMemberInput, context: ToolContext
    ) -> ToolResult:
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from accounts.services.organization_access import is_organization_admin

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to add workspace members. "
                "Only Owner or Admin roles can add members to workspaces.",
                error_code="PERMISSION_DENIED",
            )

        # By id, by name, or the current workspace; always one of this
        # organization's active workspaces.
        workspace = find_workspace(context, params.workspace_id, params.workspace_name)
        if isinstance(workspace, ToolResult):
            return workspace

        # Validate user
        try:
            target_user = User.objects.get(id=params.user_id, organization=org)
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        # Check for soft-deleted membership
        existing_deleted = WorkspaceMembership.all_objects.filter(
            workspace=workspace,
            user=target_user,
            deleted=True,
        ).first()

        if existing_deleted:
            existing_deleted.deleted = False
            existing_deleted.is_active = True
            existing_deleted.role = params.role
            existing_deleted.invited_by = actor
            existing_deleted.save()
            action = "re-added"
        else:
            membership, created = (
                WorkspaceMembership.no_workspace_objects.get_or_create(
                    workspace=workspace,
                    user=target_user,
                    defaults={
                        "role": params.role,
                        "invited_by": actor,
                        "is_active": True,
                    },
                )
            )
            if created:
                action = "added"
            else:
                old_role = membership.role
                membership.role = params.role
                membership.is_active = True
                membership.save()
                action = f"updated (role changed from {format_role(old_role)})"

        info = key_value_block(
            [
                ("User", f"{target_user.email} (`{target_user.id}`)"),
                ("Workspace", f"`{workspace.id}`"),
                ("Role", params.role),
                ("Action", action.capitalize()),
                ("Added By", actor.email),
            ]
        )
        content = section("Workspace Member Added", info)

        return ToolResult(
            content=content,
            data={
                "user_id": str(target_user.id),
                "workspace_id": str(workspace.id),
                "role": params.role,
                "action": action,
            },
        )
