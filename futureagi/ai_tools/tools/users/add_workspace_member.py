from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class AddWorkspaceMemberInput(PydanticBaseModel):
    workspace_id: UUID = Field(description="UUID of the workspace to add the member to")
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
        "If the user is already a member, their role is updated. Requires admin permissions."
    )
    category = "users"
    input_model = AddWorkspaceMemberInput

    def execute(
        self, params: AddWorkspaceMemberInput, context: ToolContext
    ) -> ToolResult:
        from django.db import transaction

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from accounts.services.organization_access import is_organization_admin

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to add workspace members. "
                "Only Owner or Admin roles can add members to workspaces.",
                error_code="PERMISSION_DENIED",
            )

        # Validate workspace
        try:
            workspace = Workspace.objects.get(
                id=params.workspace_id, organization=org, is_active=True
            )
        except Workspace.DoesNotExist:
            return ToolResult.not_found("Workspace", str(params.workspace_id))

        # Validate user
        try:
            target_user = User.objects.get(id=params.user_id, organization=org)
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        with transaction.atomic():
            # The account row first, then the membership rows, as every
            # member-changing path takes them. The organization row is read
            # under that lock, so a removal committed meanwhile is seen and
            # no workspace row is turned on for a removed member.
            target_user.lock_row()
            # A membership here that is not active (a removed member's, or
            # one an invite left) is never turned on, nor given workspaces,
            # by this tool: it comes back on by the person's accept of an
            # invite, or by an organization admin's Reactivate.
            rows_here = OrganizationMembership._base_manager.filter(
                user=target_user, organization=org
            )
            live_here = rows_here.filter(is_active=True, deleted=False).exists()
            if rows_here.exists() and not live_here:
                return ToolResult.error(
                    "This person has no active membership here. Send an invite "
                    "from Members, or reactivate them.",
                    error_code="VALIDATION_ERROR",
                )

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
                    action = f"updated (role changed from {old_role})"

        info = key_value_block(
            [
                ("User", f"{target_user.name} ({target_user.email})"),
                ("Workspace", f"{workspace.name} (`{workspace.id}`)"),
                ("Role", params.role),
                ("Action", action.capitalize()),
                ("Added By", f"{actor.name} ({actor.email})"),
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
