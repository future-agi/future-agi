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
        "Adds an active organization member to a workspace with the specified role. "
        "Updates the role if they already belong to the workspace. "
        "Requires admin permissions."
    )
    category = "users"
    input_model = AddWorkspaceMemberInput

    def execute(
        self, params: AddWorkspaceMemberInput, context: ToolContext
    ) -> ToolResult:
        from django.db import transaction

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from accounts.services import member_role_service
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.services.workspace_membership import (
            UnknownWorkspaceRole,
            workspace_role_and_level,
        )
        from ai_tools.tools.users._membership import refuse_support_session
        from tfc.constants.levels import Level
        from tfc.ee_gating import FeatureUnavailable
        from tfc.permissions.utils import can_invite_at_level
        from tfc.utils.error_codes import get_error_message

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

        # The target belongs to this organization through its active membership
        # row here, whichever organization the account itself points at.
        target_membership = (
            OrganizationMembership.no_workspace_objects.filter(
                user_id=params.user_id, organization=org, is_active=True
            )
            .select_related("user")
            .first()
        )
        if target_membership is None:
            return ToolResult.not_found("User", str(params.user_id))
        target_user = target_membership.user

        # As on the Members page: below Owner, only members below your own
        # level can be managed.
        actor_level = membership_level(actor, org)
        if (
            actor_level < Level.OWNER
            and target_membership.level_or_legacy >= actor_level
        ):
            return ToolResult.error(
                "You cannot manage a user at or above your own level.",
                error_code="PERMISSION_DENIED",
            )

        seat = WorkspaceMembership._base_manager.filter(
            workspace=workspace, user=target_user
        ).first()
        if seat is None:
            action = "added"
        elif seat.deleted:
            action = "re-added"
        else:
            action = f"updated (role changed from {seat.role})"

        # The service the Members page uses: it re-reads the target's current
        # membership under its locks, moves role and level together and keeps
        # the organization's last Owner. Under the same locks it reads the
        # actor's level and the target's again, so an Admin demoted, or a
        # target promoted, after the checks above is refused.
        try:
            with transaction.atomic():
                member_role_service.update_member_role(
                    organization=org,
                    actor=actor,
                    target_user_id=target_user.id,
                    ws_level=level,
                    workspace_id=workspace.id,
                    require_active_membership=True,
                    min_actor_level=Level.ADMIN,
                )
                # A seat added or brought back records who added it.
                if seat is None or seat.deleted:
                    WorkspaceMembership._base_manager.filter(
                        workspace=workspace, user=target_user
                    ).update(invited_by=actor)
        except FeatureUnavailable as error:
            return ToolResult.error(
                str(error.detail),
                data=error.metadata or None,
                error_code=error.error_code,
            )
        except member_role_service.MemberRoleUpdateError as error:
            return ToolResult.error(
                get_error_message(error.code),
                error_code=(
                    "PERMISSION_DENIED"
                    if error.status_code == 403
                    else "VALIDATION_ERROR"
                ),
            )

        info = key_value_block(
            [
                ("User", f"{target_user.name} ({target_user.email})"),
                (
                    "Workspace",
                    f"{workspace.display_name or workspace.name} (`{workspace.id}`)",
                ),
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
