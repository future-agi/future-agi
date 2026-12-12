from typing import Any
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


def _locked_actor_level(
    locked_actor: Any,
    actor_membership_rows: list[Any],
    organization: Any,
) -> int:
    """Compute the acting user's organization level from already-locked rows."""
    from tfc.constants.levels import Level

    if locked_actor is None or not locked_actor.is_active:
        return 0
    active_rows = [
        row for row in actor_membership_rows if row.is_active and not row.deleted
    ]
    if active_rows:
        return max(int(row.level_or_legacy) for row in active_rows)
    if actor_membership_rows:
        return 0
    if locked_actor.organization_id and locked_actor.organization_id == organization.id:
        return int(
            Level.ORG_STRING_TO_LEVEL.get(
                locked_actor.organization_role or "", Level.VIEWER
            )
        )
    return 0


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

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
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
        requested_level = Level.STRING_TO_LEVEL[params.role]
        # The requested role grants at most the actor's own organization level,
        # as for invite_users, even though it is stored as a workspace role.
        if not can_invite_at_level(membership_level(actor, org), requested_level):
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

        # Validate user: a member of this organization through its membership
        try:
            target_user = User.objects.get(
                id=params.user_id, id__in=org_member_user_ids(org)
            )
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        # Lock account rows, then organization memberships, then the workspace
        # seat, each in ascending PK order, matching invite_users and
        # member_role_service. Re-check the actor's org-Admin minimum and rank
        # ceiling on the locked rows and link the workspace seat to the
        # target's OrganizationMembership row.
        with transaction.atomic():
            locked_users = {
                user.pk: user
                for user in User.objects.select_for_update(no_key=True)
                .filter(pk__in={actor.pk, target_user.pk})
                .order_by("pk")
            }
            locked_memberships = list(
                OrganizationMembership._base_manager.select_for_update()
                .filter(user_id__in={actor.pk, target_user.pk}, organization=org)
                .order_by("id")
            )
            actor_membership_rows = [
                row for row in locked_memberships if row.user_id == actor.pk
            ]
            target_membership_rows = [
                row for row in locked_memberships if row.user_id == target_user.pk
            ]

            locked_actor = locked_users.get(actor.pk)
            actor_level = _locked_actor_level(locked_actor, actor_membership_rows, org)
            if actor_level < Level.ADMIN:
                return ToolResult.error(
                    "You do not have permission to add workspace members. "
                    "Only Owner or Admin roles can add members to workspaces.",
                    error_code="PERMISSION_DENIED",
                )
            if not can_invite_at_level(actor_level, requested_level):
                return ToolResult.error(
                    "You can't give someone a role above your own.",
                    error_code="PERMISSION_DENIED",
                )

            locked_target = locked_users.get(target_user.pk)
            if locked_target is None:
                return ToolResult.not_found("User", str(params.user_id))

            active_target_rows = [
                row
                for row in target_membership_rows
                if row.is_active and not row.deleted
            ]
            if active_target_rows:
                org_membership = active_target_rows[-1]
            elif not target_membership_rows and locked_target.organization_id == org.id:
                legacy_level = int(
                    Level.ORG_STRING_TO_LEVEL.get(
                        locked_target.organization_role or "", Level.VIEWER
                    )
                )
                org_membership = OrganizationMembership.no_workspace_objects.create(
                    user=locked_target,
                    organization=org,
                    role=Level.to_org_string(legacy_level),
                    level=legacy_level,
                    invited_by=actor,
                    is_active=True,
                )
            else:
                return ToolResult.not_found("User", str(params.user_id))

            existing_seat = (
                WorkspaceMembership._base_manager.select_for_update(of=("self",))
                .filter(workspace=workspace, user=locked_target)
                .order_by("id")
                .first()
            )
            if existing_seat is not None and existing_seat.deleted:
                existing_seat.deleted = False
                existing_seat.deleted_at = None
                existing_seat.is_active = True
                existing_seat.role = role
                existing_seat.level = level
                existing_seat.invited_by = actor
                existing_seat.organization_membership = org_membership
                existing_seat.save()
                action = "re-added"
            elif existing_seat is not None:
                old_role = existing_seat.role
                existing_seat.role = role
                existing_seat.level = level
                existing_seat.is_active = True
                existing_seat.organization_membership = org_membership
                existing_seat.save()
                action = f"updated (role changed from {old_role})"
            else:
                WorkspaceMembership._base_manager.create(
                    workspace=workspace,
                    user=locked_target,
                    role=role,
                    level=level,
                    invited_by=actor,
                    organization_membership=org_membership,
                    is_active=True,
                )
                action = "added"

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
