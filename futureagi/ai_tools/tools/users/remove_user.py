from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class RemovalRefused(Exception):
    """The actor may not take this member out of the organization. Raised
    before anything is written."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _not_an_admin_message(verb):
    return (
        f"You do not have permission to {verb} users. "
        f"Only Owner or Admin roles can {verb} users."
    )


def _rank_message(verb):
    return f"You cannot {verb} a user at or above your own level."


def removal_refusal(actor, target_user, org, *, verb):
    """Why ``actor`` may not take ``target_user`` out of ``org``, or None.

    The actor must be an org Admin or Owner, and must outrank the target as
    ``CanManageTargetUser`` reads it for the members endpoint: an Owner
    outranks everyone, anyone else only a level strictly below their own.
    The target's level is the highest of their organization rows here,
    inactive or soft-deleted ones included (``all_objects``), so a member
    removed here, or an invitee who has not joined, is judged at the level
    their row holds; a legacy member with no row, by the legacy role.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.services.organization_access import (
        is_organization_admin,
        membership_level,
    )
    from tfc.constants.levels import Level

    if not is_organization_admin(actor, org):
        return _not_an_admin_message(verb)
    actor_level = membership_level(actor, org)
    if actor_level >= Level.OWNER:
        return None
    levels = [
        row.level_or_legacy or 0
        for row in OrganizationMembership.all_objects.filter(
            user=target_user, organization=org
        )
    ]
    target_level = max(levels) if levels else membership_level(target_user, org)
    if actor_level > target_level:
        return None
    return _rank_message(verb)


def remove_from_organization(actor, target_user, org, *, verb):
    """The assistant's removal of ``target_user`` from ``org``, for the
    ``remove_user`` and ``deactivate_user`` tools: the removal the members
    endpoint makes (``remove_member_here_locked``), checked as the members
    and invite cancel endpoints check it.

    In one transaction, in the lock order every invite write takes: the
    account rows, the actor's and the target's in id order; both ranks read
    again under those locks (``removal_refusal``), so a demotion of the
    actor, or a promotion of the target, committed since an earlier check is
    seen; then the invites still pending here, locked, each one the actor
    must be allowed to cancel (``check_pending_invite_grant``); then the
    membership rows. The pending invites are cancelled, so their links no
    longer turn the membership on; the rows of an account never active go;
    any other's rows here go inactive, kept for Reactivate. As
    DeactivateUserAPIView does, the account then goes off only when no other
    organization membership is active.

    Returns how many active workspace rows here were turned off. Raises
    ``RemovalRefused`` with nothing written.
    """
    from django.db import transaction

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.services.invite_grants import InviteGrantRefused
    from accounts.views.rbac_views import remove_member_here_locked

    with transaction.atomic():
        accounts = {actor.pk: actor, target_user.pk: target_user}
        for account_id in sorted(accounts, key=str):
            accounts[account_id].lock_row()
        refusal = removal_refusal(actor, target_user, org, verb=verb)
        if refusal is not None:
            raise RemovalRefused(refusal)
        target_membership = (
            OrganizationMembership.no_workspace_objects.filter(
                user=target_user, organization=org
            )
            .order_by("-created_at")
            .first()
        )
        try:
            ws_count = remove_member_here_locked(
                org, target_user, target_membership, actor=actor
            )
        except InviteGrantRefused as exc:
            raise RemovalRefused(exc.message) from None
        has_other_orgs = OrganizationMembership.no_workspace_objects.filter(
            user=target_user, is_active=True
        ).exists()
        if not has_other_orgs:
            # Recorded as this organization's, so only it can turn the
            # account back on. One that is already off keeps its source.
            target_user.deactivate_account(org.id)
    return ws_count


class RemoveUserInput(PydanticBaseModel):
    user_id: UUID = Field(
        description="UUID of the user to remove from the organization"
    )


@register_tool
class RemoveUserTool(BaseTool):
    name = "remove_user"
    description = (
        "Removes a user from the organization: their organization and workspace "
        "memberships here go inactive, and any invite still pending for them "
        "here is cancelled. The account itself is deactivated only "
        "when the user has no other active organization. Requires Owner or "
        "Admin permissions, above the user's own level unless an Owner."
    )
    category = "users"
    input_model = RemoveUserInput

    def execute(self, params: RemoveUserInput, context: ToolContext) -> ToolResult:
        from accounts.models.user import User
        from accounts.services.organization_access import is_organization_admin
        from accounts.views.workspace_management import clear_user_redis_cache
        from sockets.membership import close_sockets_for_membership

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                _not_an_admin_message("remove"),
                error_code="PERMISSION_DENIED",
            )

        try:
            target_user = User.objects.get(id=params.user_id, organization=org)
        except User.DoesNotExist:
            return ToolResult.not_found("User", str(params.user_id))

        # Prevent self-removal
        if target_user.id == actor.id:
            return ToolResult.error(
                "You cannot remove yourself from the organization.",
                error_code="VALIDATION_ERROR",
            )

        refusal = removal_refusal(actor, target_user, org, verb="remove")
        if refusal is not None:
            return ToolResult.error(refusal, error_code="PERMISSION_DENIED")

        try:
            ws_count = remove_from_organization(actor, target_user, org, verb="remove")
        except RemovalRefused as exc:
            return ToolResult.error(exc.message, error_code="PERMISSION_DENIED")

        # After the commit, so no request in between caches the rows as on.
        clear_user_redis_cache(target_user.id)
        # The membership bulk updates above send no model signal.
        close_sockets_for_membership(target_user.id, org.id)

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
