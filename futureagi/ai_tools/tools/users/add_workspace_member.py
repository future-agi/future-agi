from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from accounts.services.hard_erase_issuance_entry import tool_issuance_entry
from accounts.services.identity_issuance import issue_membership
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

    @tool_issuance_entry
    def execute(
        self, params: AddWorkspaceMemberInput, context: ToolContext
    ) -> ToolResult:
        from accounts.models.user import User
        from accounts.models.workspace import (
            OrganizationRoles,
            Workspace,
            WorkspaceMembership,
        )
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.services.workspace_membership import (
            UnknownWorkspaceRole,
            workspace_role_and_level,
        )
        from accounts.utils import resolve_org_role
        from tfc.constants.levels import Level
        from tfc.permissions.utils import can_invite_at_level

        org = context.organization
        actor = context.user

        # Permission check: the live membership in this organization decides,
        # not the account's organization_role.
        actor_role = resolve_org_role(actor, org)
        if actor_role not in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
            OrganizationRoles.MEMBER,
        ]:
            return ToolResult.error(
                "You do not have permission to add workspace members. "
                "Only Owner or Admin roles can add members to workspaces.",
                error_code="PERMISSION_DENIED",
            )

        try:
            role, level = workspace_role_and_level(params.role)
        except UnknownWorkspaceRole as error:
            return ToolResult.error(str(error), error_code="VALIDATION_ERROR")
        # The requested role grants at most the actor's own organization level,
        # as for invite_users, even though it is stored as a workspace role.
        if not can_invite_at_level(
            membership_level(actor, org), Level.STRING_TO_LEVEL[params.role]
        ):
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

        # Validate user
        try:
            target_user = User.objects.get(id=params.user_id, organization=org)
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        from accounts.services.offboarding import actor_outranks_in_workspace
        from tfc.constants.levels import Level
        from tfc.permissions.rbac import CanManageTargetUser
        from tfc.permissions.utils import can_invite_at_level
        from tfc.utils.error_codes import get_error_message
        from tfc.utils.tenant_scope import counts_as_member

        # Someone removed from the organization gets no seat back here.
        if not counts_as_member(target_user, org):
            return ToolResult.not_found("User", str(params.user_id))

        role = Level.normalize_ws_role(params.role)
        allowed_roles = sorted(set(Level.LEVEL_TO_WS_ROLE.values()))
        if role not in allowed_roles:
            return ToolResult.error(
                f"Invalid role '{params.role}'. "
                f"Must be one of: {', '.join(allowed_roles)}.",
                error_code="VALIDATION_ERROR",
            )
        level = Level.STRING_TO_LEVEL[role]

        # Nobody grants above their own rank in the organization.
        if not can_invite_at_level(Level.STRING_TO_LEVEL.get(actor_role, 0), level):
            return ToolResult.error(
                get_error_message("ROLE_ASSIGN_FORBIDDEN"),
                error_code="PERMISSION_DENIED",
            )

        # Check for soft-deleted membership
        existing_deleted = WorkspaceMembership.all_objects.filter(
            workspace=workspace,
            user=target_user,
            deleted=True,
        ).first()

        # Creating, restoring, reactivating or rewriting a seat follows the
        # member-removal rank rule; below Admin only an admin of this workspace
        # acts, and never on their own seat. Only a live seat that already
        # matches is left as it is without a check.
        live = WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace, user=target_user
        ).first()
        writes = (
            existing_deleted is not None
            or live is None
            or live.role != role
            or live.level_or_legacy != level
            or not live.is_active
        )
        if writes and not actor_outranks_in_workspace(
            actor_role, actor, target_user, workspace
        ):
            return ToolResult.error(
                CanManageTargetUser.message, error_code="PERMISSION_DENIED"
            )

        if existing_deleted:
            existing_deleted.deleted = False
            existing_deleted.is_active = True
            existing_deleted.role = role
            existing_deleted.level = level
            existing_deleted.invited_by = actor
            existing_deleted.save()
            action = "re-added"
        else:
            membership, created = issue_membership(
                WorkspaceMembership.no_workspace_objects,
                "get_or_create",
                workspace=workspace,
                user=target_user,
                defaults={
                    "role": role,
                    "level": level,
                    "invited_by": actor,
                    "is_active": True,
                },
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
