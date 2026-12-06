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

        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from accounts.services import member_role_service
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.views.workspace_management import lock_pending_invites
        from tfc.constants.levels import Level

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to add workspace members. "
                "Only Owner or Admin roles can add members to workspaces.",
                error_code="PERMISSION_DENIED",
            )

        # Only a workspace role is accepted; its level is written with it.
        ws_role = Level.normalize_ws_role(params.role)
        if ws_role not in set(Level.LEVEL_TO_WS_ROLE.values()):
            return ToolResult.validation_error(
                "Role must be workspace_admin, workspace_member or workspace_viewer."
            )
        ws_level = Level.from_string(ws_role)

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

        # The seat change and the link reset below commit together or not at
        # all. The account is locked first, as the accept view locks it.
        with transaction.atomic():
            locked = (
                User.objects.select_for_update(no_key=True)
                .filter(pk=target_user.pk)
                .first()
            )
            # A deactivated account comes back only through Reactivate.
            if locked is not None and locked.is_deactivated:
                return ToolResult.validation_error(
                    "This account is deactivated; reactivate it before adding "
                    "it to a workspace."
                )
            # Then the target's pending invites, in pk order, before any org
            # row or seat; the later reads of them re-lock rows already held.
            lock_pending_invites(org, [target_user.email])
            grants_before = member_role_service.pending_invite_grants(org, target_user)
            waiting = member_role_service.pending_workspace_invitee_rows(
                org, [target_user.email.lower()], user_ids=[target_user.pk]
            )
            seat = (
                WorkspaceMembership._base_manager.select_for_update()
                .filter(workspace=workspace, user=target_user)
                .first()
            )
            # A pending invite is changed only by an actor ranked above it.
            if not member_role_service.actor_outranks_pending_invites(
                organization=org,
                actor_level=membership_level(actor, org),
                target_user=target_user,
            ):
                return ToolResult.permission_denied(
                    "You can't change the pending invite of someone ranked at "
                    "or above you."
                )

            # Check for soft-deleted membership
            existing_deleted = WorkspaceMembership.all_objects.filter(
                workspace=workspace,
                user=target_user,
                deleted=True,
            ).first()

            # A pending invitee's seat is recorded inactive, with the invite's
            # entry for this workspace; accepting the invite activates it.
            if waiting:
                if seat is None:
                    action = "added"
                elif seat.deleted:
                    action = "re-added"
                else:
                    action = f"updated (role changed from {seat.role})"
                member_role_service.assign_pending_workspace_seat(
                    org_membership=waiting[0],
                    workspace=workspace,
                    seat=seat,
                    level=ws_level,
                    actor=actor,
                )
            # Changes to an existing membership also update a pending invite's
            # entry for this workspace, which the invite accept applies.
            elif existing_deleted:
                existing_deleted.deleted = False
                existing_deleted.is_active = True
                existing_deleted.invited_by = actor
                member_role_service.set_member_workspace_role(
                    organization=org,
                    target_user=target_user,
                    membership=existing_deleted,
                    role=ws_role,
                    level=ws_level,
                )
                action = "re-added"
            else:
                membership, created = (
                    WorkspaceMembership.no_workspace_objects.get_or_create(
                        workspace=workspace,
                        user=target_user,
                        defaults={
                            "role": ws_role,
                            "level": ws_level,
                            "invited_by": actor,
                            "is_active": True,
                        },
                    )
                )
                if created:
                    action = "added"
                else:
                    old_role = membership.role
                    membership.is_active = True
                    member_role_service.set_member_workspace_role(
                        organization=org,
                        target_user=target_user,
                        membership=membership,
                        role=ws_role,
                        level=ws_level,
                    )
                    action = f"updated (role changed from {old_role})"

            # A raise makes accept links sent before it unusable; the invitee
            # is sent a new one, from this actor, once this commits.
            if member_role_service.invalidate_invite_links_after_raise(
                organization=org,
                target_user=target_user,
                before=grants_before,
                resend_from=actor,
            ):
                member_role_service.record_invite_editor(
                    organization=org, target_user=target_user, actor=actor
                )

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
