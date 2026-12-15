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
        description=(
            "Role to assign: workspace_admin, workspace_member, or "
            "workspace_viewer. An organization role (Owner, Admin, Member, "
            "Viewer) is stored as the matching workspace role."
        ),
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

        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from accounts.services.member_role_service import (
            lock_member_role_rows,
            locked_org_level,
        )
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.services.workspace_membership import (
            UnknownWorkspaceRole,
            workspace_role_and_level,
        )
        from ai_tools.tools.users._membership import (
            org_member_user_ids,
            refuse_support_session,
        )
        from tfc.constants.levels import Level
        from tfc.permissions.utils import can_invite_at_level

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to add workspace members. "
                "Only Owner or Admin roles can add members to workspaces.",
                error_code="PERMISSION_DENIED",
            )

        try:
            role, level = workspace_role_and_level(params.role)
        except UnknownWorkspaceRole as error:
            return ToolResult.error(str(error), error_code="VALIDATION_ERROR")
        requested_org_level = Level.STRING_TO_LEVEL[params.role]
        # The requested role grants at most the actor's own organization level,
        # as for invite_users, even though it is stored as a workspace role.
        if not can_invite_at_level(membership_level(actor, org), requested_org_level):
            return ToolResult.error(
                "You can't give someone a role above your own.",
                error_code="PERMISSION_DENIED",
            )

        # Validate workspace
        try:
            workspace = Workspace.objects.get(
                id=params.workspace_id, organization=org, is_active=True
            )
        except Workspace.DoesNotExist:
            return ToolResult.not_found("Workspace", str(params.workspace_id))

        # Serialize with concurrent role changes and removals using the shared
        # lock order (accounts -> organization memberships -> workspace seats).
        with transaction.atomic():
            locked = lock_member_role_rows(
                organization=org,
                actor_id=actor.pk,
                target_user_id=params.user_id,
                lock_seats=True,
                include_owner_rows=False,
            )
            if not locked.active_by_id.get(actor.pk):
                return ToolResult.error(
                    "You do not have permission to add workspace members. "
                    "Only Owner or Admin roles can add members to workspaces.",
                    error_code="PERMISSION_DENIED",
                )
            actor_level = locked_org_level(actor, org, locked.org_memberships)
            if actor_level < Level.ADMIN:
                return ToolResult.error(
                    "You do not have permission to add workspace members. "
                    "Only Owner or Admin roles can add members to workspaces.",
                    error_code="PERMISSION_DENIED",
                )
            if not can_invite_at_level(actor_level, requested_org_level):
                return ToolResult.error(
                    "You can't give someone a role above your own.",
                    error_code="PERMISSION_DENIED",
                )

            # Validate user: a member of this organization through its membership
            try:
                target_user = User.objects.get(
                    id=params.user_id, id__in=org_member_user_ids(org)
                )
            except User.DoesNotExist:
                return ToolResult.not_found("User", str(params.user_id))

            target_level = locked_org_level(
                target_user, org, locked.org_memberships, include_inactive=True
            )
            if actor_level < Level.OWNER and target_level >= actor_level:
                return ToolResult.error(
                    "Only Owners can manage workspace membership for another Admin or Owner.",
                    error_code="PERMISSION_DENIED",
                )

            # Check for soft-deleted membership. The base manager skips the chat
            # workspace filter, so the target workspace alone picks the row.
            existing_deleted = WorkspaceMembership._base_manager.filter(
                workspace=workspace,
                user=target_user,
                deleted=True,
            ).first()

            if existing_deleted:
                existing_deleted.deleted = False
                existing_deleted.deleted_at = None
                existing_deleted.is_active = True
                existing_deleted.role = role
                existing_deleted.level = level
                existing_deleted.invited_by = actor
                existing_deleted.save()
                action = "re-added"
            else:
                membership, created = (
                    WorkspaceMembership.no_workspace_objects.get_or_create(
                        workspace=workspace,
                        user=target_user,
                        defaults={
                            "role": role,
                            "level": level,
                            "invited_by": actor,
                            "is_active": True,
                        },
                    )
                )
                if created:
                    action = "added"
                else:
                    old_role = membership.role
                    membership.role = role
                    membership.level = level
                    membership.is_active = True
                    membership.save()
                    action = f"updated (role changed from {old_role})"

        info = key_value_block(
            [
                ("User", f"{target_user.name} ({target_user.email})"),
                ("Workspace", f"{workspace.name} (`{workspace.id}`)"),
                ("Role", role),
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
                "role": role,
                "action": action,
            },
        )
