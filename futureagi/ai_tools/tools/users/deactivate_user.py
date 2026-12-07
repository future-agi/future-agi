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
        "memberships here go inactive, any invite still pending for them here "
        "is cancelled, and their data is preserved. The account itself is "
        "turned off, so the user can no longer log in, only when they have no "
        "other active organization. Requires admin permissions, above the "
        "user's own level unless an Owner."
    )
    category = "users"
    input_model = DeactivateUserInput

    def execute(self, params: DeactivateUserInput, context: ToolContext) -> ToolResult:
        from accounts.models.user import User
        from accounts.services.organization_access import is_organization_admin
        from accounts.views.workspace_management import clear_user_redis_cache
        from ai_tools.tools.users.remove_user import (
            RemovalRefused,
            removal_refusal,
            remove_from_organization,
        )
        from sockets.membership import close_sockets_for_membership

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to deactivate users. "
                "Only Owner or Admin roles can deactivate users.",
                error_code="PERMISSION_DENIED",
            )

        try:
            target_user = User.objects.get(id=params.user_id, organization=org)
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        # Prevent self-deactivation
        if target_user.id == actor.id:
            return ToolResult.error(
                "You cannot deactivate your own account.",
                error_code="VALIDATION_ERROR",
            )

        refusal = removal_refusal(actor, target_user, org, verb="deactivate")
        if refusal is not None:
            return ToolResult.error(refusal, error_code="PERMISSION_DENIED")

        if not target_user.is_active:
            return ToolResult.error(
                f"User {target_user.email} is already deactivated.",
                error_code="VALIDATION_ERROR",
            )

        # The removal remove_user makes (``remove_from_organization``): under
        # the account locks, both ranks read again and each pending invite
        # here checked; the invites cancelled, so their links no longer turn
        # the membership on; the memberships here inactive, kept; the account
        # off only when no other organization membership is active.
        try:
            remove_from_organization(actor, target_user, org, verb="deactivate")
        except RemovalRefused as exc:
            return ToolResult.error(exc.message, error_code="PERMISSION_DENIED")

        # After the commit, so no request in between caches the rows as on.
        clear_user_redis_cache(target_user.id)
        # The membership bulk updates above send no model signal.
        close_sockets_for_membership(target_user.id, org.id)

        # The account stays on when another organization membership is active.
        # Read from the row: the removal above may have turned it off.
        if User.objects.filter(pk=target_user.pk, is_active=True).exists():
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
