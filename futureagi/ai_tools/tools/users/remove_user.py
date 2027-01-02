from typing import Any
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

        from accounts.key_cache import disable_member_org_keys_on_commit
        from accounts.models.organization_invite import OrganizationInvite
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from accounts.services import workspace_members
        from accounts.services.gateway_key_refs import (
            revoke_member_gateway_keys_in_atomic,
            revoke_member_mcp_oauth_grants,
        )
        from accounts.services.member_role_service import (
            lock_member_role_rows,
            locked_org_level,
        )
        from accounts.services.organization_access import (
            can_manage_member,
            is_organization_admin,
        )
        from accounts.services.service_grants import revoke_person_grants
        from accounts.views.workspace_management import (
            SessionCacheUnavailableError,
            clear_user_redis_cache,
            is_last_active_owner,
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

        # Prevent self-removal
        if params.user_id == actor.id:
            return ToolResult.error(
                "You cannot remove yourself from the organization.",
                error_code="VALIDATION_ERROR",
            )

        # As DeactivateUserAPIView does: the memberships in this organization
        # go inactive (kept, so Reactivate can restore them), and the account
        # goes off only when its user is a member of no other organization. Lock
        # order: account rows -> organization memberships -> workspace seats.
        try:
            with transaction.atomic():
                locked = lock_member_role_rows(
                    organization=org,
                    actor_id=actor.pk,
                    target_user_id=params.user_id,
                    lock_invites=True,
                    lock_seats=True,
                )
                # Another change can have come first: see deactivate_user.
                actor = User.objects.get(pk=actor.pk)
                if not actor.is_active:
                    return ToolResult.error(
                        "You do not have permission to remove users. "
                        "Only Owner or Admin roles can remove users.",
                        error_code="PERMISSION_DENIED",
                    )
                actor_level = locked_org_level(actor, org, locked.org_memberships)
                if actor_level < Level.ADMIN:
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

                target_level = locked_org_level(
                    target_user, org, locked.org_memberships, include_inactive=True
                )
                if not can_manage_member(
                    actor,
                    target_user,
                    org,
                    actor_level=actor_level,
                    target_level=target_level,
                ):
                    if target_level >= Level.OWNER:
                        return ToolResult.error(
                            "Only Owners can remove another Owner.",
                            error_code="PERMISSION_DENIED",
                        )
                    return ToolResult.error(
                        "Only Owners can remove another Admin.",
                        error_code="PERMISSION_DENIED",
                    )

                if is_last_active_owner(target_user, org):
                    return ToolResult.error(
                        "The last Owner cannot be removed.",
                        error_code="VALIDATION_ERROR",
                    )

                OrganizationInvite.cancel_pending_for(target_user, org)
                removed_membership = OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, organization=org
                ).first()
                OrganizationMembership.no_workspace_objects.filter(
                    user=target_user, organization=org
                ).update(is_active=False)
                if removed_membership is None and target_user.organization_id == org.id:
                    target_user.organization = None
                    target_user.save(update_fields=["organization"])
                has_other_orgs = workspace_members.is_member_elsewhere(target_user, org)
                # Sessions in other organizations stay while the account stays on.
                sessions: dict[str, Any] = (
                    {"organization_id": org.id, "include_unscoped": True}
                    if has_other_orgs
                    else {}
                )
                revoke_user_sessions_in_atomic(target_user.id, **sessions)
                transaction.on_commit(
                    lambda: clear_user_redis_cache(target_user.id, **sessions)
                )
                removed_ws_ids = list(
                    WorkspaceMembership.no_workspace_objects.filter(
                        user=target_user,
                        workspace__organization=org,
                        is_active=True,
                    ).values_list("workspace_id", flat=True)
                )
                ws_count = WorkspaceMembership.no_workspace_objects.filter(
                    user=target_user,
                    workspace__organization=org,
                    is_active=True,
                ).update(is_active=False)
                if removed_ws_ids:
                    from accounts.signals.membership_signals import (
                        schedule_virtual_bundle_group_resync,
                    )

                    schedule_virtual_bundle_group_resync(
                        org.id, workspace_ids=removed_ws_ids
                    )
                # Every organization's AI Gateway keys go with an account that
                # is turned off, else only those created in this organization.
                revoke_member_gateway_keys_in_atomic(
                    org if has_other_orgs else None,
                    target_user.id,
                    report_organization=org,
                    actor=actor,
                )
                revoke_member_mcp_oauth_grants(target_user.id, organization_id=org.id)
                revoke_person_grants(target_user.id, org.id)
                disabled_api_key_count = disable_member_org_keys_on_commit(
                    target_user.id, org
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
        audit_changes: dict[str, object] = {
            "role": removed_membership.role if removed_membership else None,
            "level": removed_membership.level if removed_membership else None,
        }
        if disabled_api_key_count:
            audit_changes["disabled_api_keys"] = disabled_api_key_count
        log_audit(
            organization=org,
            action="member.removed",
            scope="organization",
            target_id=target_user.id,
            changes=audit_changes,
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
