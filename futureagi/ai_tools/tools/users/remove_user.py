from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class RemoveUserInput(PydanticBaseModel):
    user_id: UUID = Field(
        description="UUID of the user to remove from the organization"
    )


@register_tool
class RemoveUserTool(BaseTool):
    name = "remove_user"
    description = (
        "Removes a user from the organization: their organization and workspace "
        "memberships here go inactive. The account itself is deactivated only "
        "when the user has no other active organization. Requires Owner or "
        "Admin permissions."
    )
    category = "users"
    input_model = RemoveUserInput

    def execute(self, params: RemoveUserInput, context: ToolContext) -> ToolResult:
        from django.db import transaction

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.views.workspace_management import (
            SessionCacheUnavailableError,
            clear_user_redis_cache,
            revoke_user_sessions_in_atomic,
        )
        from ai_tools.tools.users._membership import (
            org_member_user_ids,
            refuse_support_session,
        )
        from sockets.membership import close_sockets_for_membership
        from tfc.constants.levels import Level
        from tfc.utils.audit import log_audit

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to remove users. "
                "Only Owner or Admin roles can remove users.",
                error_code="PERMISSION_DENIED",
            )

        try:
            target_user = User.objects.get(
                id=params.user_id, id__in=org_member_user_ids(org)
            )
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        # Prevent self-removal
        if target_user.id == actor.id:
            return ToolResult.error(
                "You cannot remove yourself from the organization.",
                error_code="VALIDATION_ERROR",
            )

        if (
            membership_level(target_user, org) >= Level.OWNER
            and membership_level(actor, org) < Level.OWNER
        ):
            return ToolResult.error(
                "Only Owners can remove another Owner.",
                error_code="PERMISSION_DENIED",
            )

        # As DeactivateUserAPIView does: the memberships in this organization
        # go inactive (kept, so Reactivate can restore them), and the account
        # goes off only when no other organization membership is active. Lock
        # order: the account row, then its membership rows.
        try:
            with transaction.atomic():
                target_user.lock_row()
                revoke_user_sessions_in_atomic(target_user.id)
                transaction.on_commit(lambda: clear_user_redis_cache(target_user.id))
                removed_membership = OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, organization=org
                ).first()
                OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, organization=org
                ).update(is_active=False)
                if removed_membership is None and target_user.organization_id == org.id:
                    target_user.organization = None
                    target_user.save(update_fields=["organization"])
                ws_count = WorkspaceMembership.no_workspace_objects.filter(
                    user=target_user,
                    workspace__organization=org,
                    is_active=True,
                ).update(is_active=False)
                has_other_orgs = OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, is_active=True
                ).exists() or (
                    target_user.organization_id is not None
                    and target_user.organization_id != org.id
                )
                if not has_other_orgs:
                    # Recorded as this organization's, so only it can turn the
                    # account back on. One that is already off keeps its source.
                    target_user.deactivate_account(org.id)
        except SessionCacheUnavailableError:
            return ToolResult.error(
                "Session cache unavailable; user removal aborted.",
                error_code="SERVICE_UNAVAILABLE",
            )

        # The membership bulk updates above send no model signal.
        close_sockets_for_membership(target_user.id, org.id)

        # As the Members page records the same removal.
        log_audit(
            organization=org,
            action="member.removed",
            scope="organization",
            target_id=target_user.id,
            changes={
                "role": removed_membership.role if removed_membership else None,
                "level": removed_membership.level if removed_membership else None,
            },
            actor=actor,
        )

        if target_user.is_active:
            action = (
                "User has been removed from all workspaces in this organization. "
                "Their account stays active for their other organizations."
            )
        else:
            action = "User has been deactivated and removed from all workspaces."
        info = key_value_block(
            [
                ("User", f"{target_user.name} ({target_user.email})"),
                ("User ID", f"`{target_user.id}`"),
                ("Status", "Removed"),
                ("Workspace Memberships Removed", str(ws_count)),
                ("Action", action),
            ]
        )
        content = section("User Removed", info)

        return ToolResult(
            content=content,
            data={
                "user_id": str(target_user.id),
                "email": target_user.email,
                "workspaces_removed": ws_count,
            },
        )
