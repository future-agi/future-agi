from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class DeactivateUserInput(PydanticBaseModel):
    user_id: UUID = Field(description="UUID of the user to deactivate")


@register_tool
class DeactivateUserTool(BaseTool):
    name = "deactivate_user"
    description = (
        "Deactivates a user in this organization (soft disable): their "
        "memberships here go inactive and their data is preserved. The account "
        "itself is turned off, so the user can no longer log in, only when they "
        "have no other active organization. Requires admin permissions."
    )
    category = "users"
    input_model = DeactivateUserInput

    def execute(self, params: DeactivateUserInput, context: ToolContext) -> ToolResult:
        from django.db import transaction
        from django.utils import timezone

        from accounts.key_cache import disable_member_org_keys_on_commit
        from accounts.models.organization_invite import OrganizationInvite
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from accounts.services.gateway_key_refs import (
            revoke_member_gateway_keys_in_atomic,
            revoke_member_mcp_oauth_grants,
        )
        from accounts.services.organization_access import (
            can_manage_member,
            is_organization_admin,
            target_membership_level,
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

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to deactivate users. "
                "Only Owner or Admin roles can deactivate users.",
                error_code="PERMISSION_DENIED",
            )

        try:
            target_user = User.objects.get(
                id=params.user_id, id__in=org_member_user_ids(org)
            )
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        # Prevent self-deactivation
        if target_user.id == actor.id:
            return ToolResult.error(
                "You cannot deactivate your own account.",
                error_code="VALIDATION_ERROR",
            )

        if not can_manage_member(actor, target_user, org):
            if target_membership_level(target_user, org) >= Level.OWNER:
                return ToolResult.error(
                    "Only Owners can deactivate another Owner.",
                    error_code="PERMISSION_DENIED",
                )
            return ToolResult.error(
                "Only Owners can deactivate another Admin.",
                error_code="PERMISSION_DENIED",
            )

        if not target_user.is_active:
            return ToolResult.error(
                f"User {target_user.email} is already deactivated.",
                error_code="VALIDATION_ERROR",
            )

        # As DeactivateUserAPIView does: the memberships in this organization
        # go inactive, and the account goes off only when no other
        # organization membership is active. Lock order: the account row,
        # then its membership rows.
        try:
            with transaction.atomic():
                target_user.lock_row()
                OrganizationInvite.cancel_pending_for(target_user, org)
                revoke_user_sessions_in_atomic(target_user.id)
                transaction.on_commit(lambda: clear_user_redis_cache(target_user.id))
                OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, organization=org
                ).update(is_active=False, updated_at=timezone.now())
                deactivated_ws_ids = list(
                    WorkspaceMembership.no_workspace_objects.filter(
                        user=target_user,
                        workspace__organization=org,
                        is_active=True,
                    ).values_list("workspace_id", flat=True)
                )
                WorkspaceMembership.no_workspace_objects.filter(
                    user=target_user, workspace__organization=org
                ).update(is_active=False)
                if deactivated_ws_ids:
                    from accounts.signals.membership_signals import (
                        schedule_virtual_bundle_group_resync,
                    )

                    schedule_virtual_bundle_group_resync(
                        org.id, workspace_ids=deactivated_ws_ids
                    )
                has_other_orgs = OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, is_active=True
                ).exists()
                # Every organization's AI Gateway keys go with an account that
                # is turned off, else only those created in this organization.
                revoke_member_gateway_keys_in_atomic(
                    org if has_other_orgs else None,
                    target_user.id,
                    report_organization=org,
                    actor=actor,
                )
                revoke_member_mcp_oauth_grants(target_user.id, organization_id=org.id)
                disable_member_org_keys_on_commit(target_user.id, org)
                if not has_other_orgs:
                    # Recorded as this organization's, so only it can turn the
                    # account back on.
                    target_user.deactivate_account(org.id)
        except SessionCacheUnavailableError:
            return ToolResult.error(
                "Session cache unavailable; user deactivation aborted.",
                error_code="SERVICE_UNAVAILABLE",
            )

        # The membership bulk updates above send no model signal.
        close_sockets_for_membership(target_user.id, org.id)

        # The account stays on when another organization membership is active.
        if has_other_orgs:
            status = "Deactivated in this organization"
            action = (
                "User is removed from this organization. Their account stays "
                "active for their other organizations."
            )
        else:
            status = "Deactivated"
            action = "User can no longer log in. Data is preserved."
        info = key_value_block(
            [
                ("User", f"{target_user.name} ({target_user.email})"),
                ("User ID", f"`{target_user.id}`"),
                ("Status", status),
                ("Action", action),
            ]
        )
        content = section("User Deactivated", info)

        return ToolResult(
            content=content,
            data={
                "user_id": str(target_user.id),
                "email": target_user.email,
                "is_active": target_user.is_active,
            },
        )
