from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class UpdateUserRoleInput(PydanticBaseModel):
    user_id: UUID = Field(description="UUID of the user whose role to update")
    new_role: str = Field(
        description=(
            "New role to assign. Organization-level: Owner, Admin, Member, Viewer. "
            "Workspace-level: workspace_admin, workspace_member, workspace_viewer."
        )
    )
    level: str = Field(
        description="Level at which to change the role: 'org' or 'workspace'"
    )
    workspace_id: UUID | None = Field(
        default=None,
        description="Workspace UUID (required when level='workspace')",
    )


_ORG_ROLES = ("Owner", "Admin", "Member", "Viewer")
_WORKSPACE_ROLES = ("workspace_admin", "workspace_member", "workspace_viewer")


def _role_targets(org):
    """The accounts whose role this organization may change: its members, and
    an account with a membership row here that waits on a pending invite here,
    as the Members page allows. Nobody else, whichever organization the
    account is homed in."""
    from django.db.models import Exists, OuterRef, Q

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from ai_tools.tools.users._membership import org_member_user_ids

    rows_here = OrganizationMembership.no_workspace_objects.filter(
        organization=org
    ).values("user_id")
    invite_here = OrganizationInvite.objects.filter(
        organization=org,
        status=InviteStatus.PENDING,
        target_email__iexact=OuterRef("email"),
    )
    return User.objects.filter(
        Q(id__in=org_member_user_ids(org)) | (Q(id__in=rows_here) & Exists(invite_here))
    )


def _apply(org, actor, target_user, **levels) -> tuple[dict, ToolResult | None]:
    """Change the role through the service the Members page uses, so role and level
    move together; a refusal comes back as the tool's error. Returns the
    service's change record with it."""
    from accounts.services import member_role_service
    from tfc.ee_gating import FeatureUnavailable
    from tfc.utils.error_codes import get_error_message

    try:
        changes = member_role_service.update_member_role(
            organization=org, actor=actor, target_user_id=target_user.id, **levels
        )
    except FeatureUnavailable as error:
        return {}, ToolResult.error(
            str(error.detail),
            data=error.metadata or None,
            error_code=error.error_code,
        )
    except member_role_service.MemberRoleUpdateError as error:
        return {}, ToolResult.error(
            get_error_message(error.code),
            error_code=(
                "PERMISSION_DENIED" if error.status_code == 403 else "VALIDATION_ERROR"
            ),
        )
    return changes, None


def _record_role_change(org, actor, target_user, changes) -> None:
    """Record the change in the organization's audit trail, as the Members
    page does for the same edit."""
    from tfc.utils.audit import log_audit

    log_audit(
        organization=org,
        action="member.role_updated",
        scope="organization",
        target_id=target_user.id,
        changes=changes,
        actor=actor,
    )


class _Refused(Exception):
    """Carries the tool's error out of its transaction, which rolls back."""

    def __init__(self, result: ToolResult):
        super().__init__(result.content)
        self.result: ToolResult = result


_PENDING_INVITE_REFUSED = (
    "This user has a pending invite you can't change here. Resend or change "
    "it on the Members page."
)


def _apply_org_level(org, actor, target_user, org_level) -> dict:
    """An organization role change through the service the Members page uses
    also rewrites any pending invite for the account's address: its level,
    and for Admin or above its workspace seats. Each such invite must be one
    the actor may change, by the rule the invite tool applies, or nothing is
    written. Each one rewritten then records the actor as its inviter, as an
    invite the actor writes does, so its accept writes the memberships as
    invited by them.

    Lock order: the account, then its pending invites, both before the
    invites are weighed; then the service writes the membership and the
    workspace seats, and rewrites the invites already held. That is the
    order the invite tool takes for an address with an account (the
    account, the pending invite, the membership, the seats), so the two
    meet on the account row first and never wait on each other in a
    cycle. The service alone takes the account, the membership, the seats,
    then the invites; it takes the account first as well, so it and this
    tool also meet there first."""
    from accounts.models.organization_invite import (
        InviteStatus,
        OrganizationInvite,
    )
    from accounts.services.organization_access import membership_level
    from ai_tools.tools.users._pending_invites import may_replace_pending_invite

    pending_invites = OrganizationInvite.objects.filter(
        organization=org,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    )
    actor_level = membership_level(actor, org)
    weighed = list(pending_invites.select_for_update().order_by("id"))
    if not all(
        may_replace_pending_invite(actor, actor_level, invite) for invite in weighed
    ):
        raise _Refused(
            ToolResult.error(_PENDING_INVITE_REFUSED, error_code="PERMISSION_DENIED")
        )
    changes, refused = _apply(org, actor, target_user, org_level=org_level)
    if refused is not None:
        raise _Refused(refused)
    weighed_pks = [invite.pk for invite in weighed]
    # One written since the lock was not weighed. The service above
    # rewrites every pending invite for the address, that one too,
    # so the change is refused and nothing of it is kept.
    if pending_invites.exclude(pk__in=weighed_pks).exists():
        raise _Refused(
            ToolResult.error(_PENDING_INVITE_REFUSED, error_code="PERMISSION_DENIED")
        )
    # Only the invites weighed above: one written after that check
    # was never weighed, so it keeps its inviter.
    OrganizationInvite.objects.filter(pk__in=weighed_pks).update(invited_by=actor)
    return changes


@register_tool
class UpdateUserRoleTool(BaseTool):
    name = "update_user_role"
    description = (
        "Changes a user's role at the organization or workspace level. "
        "Requires admin permissions. For workspace-level changes, a workspace_id must be provided."
    )
    category = "users"
    input_model = UpdateUserRoleInput

    def execute(self, params: UpdateUserRoleInput, context: ToolContext) -> ToolResult:
        from django.db import transaction

        from accounts.services.organization_access import is_organization_admin
        from ai_tools.tools.users._membership import refuse_support_session

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to update user roles. "
                "Only Owner or Admin roles can change user roles.",
                error_code="PERMISSION_DENIED",
            )

        try:
            with transaction.atomic():
                return self._update_role(params, org, actor)
        except _Refused as refusal:
            return refusal.result

    def _update_role(self, params: UpdateUserRoleInput, org, actor) -> ToolResult:
        from django.db.models import Q

        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from accounts.services.member_role_service import legacy_owner_accounts_q
        from accounts.services.organization_access import (
            can_manage_member,
            target_membership_level,
        )
        from tfc.constants.levels import Level

        # Resolve under the first lock so every check sees the same home and
        # email. The locking read is scoped to this organization: an account
        # that is not a target here is neither locked nor waited on, and costs
        # the same one statement as a missing one. The actor and the legacy
        # Owners are locked with it, in id order: the service below and the
        # tools that take a member out lock the same accounts in that order, so
        # none of them waits in a cycle. Only account rows, so the lock order
        # stays the accounts first. Checked again under the lock, which may
        # have waited on a change to the membership.
        targets = _role_targets(org)
        accounts = (
            User.objects.select_for_update(no_key=True, of=("self",))
            .filter(
                legacy_owner_accounts_q(org)
                | Q(pk=actor.pk)
                | Q(pk=params.user_id, pk__in=targets.values("pk"))
            )
            .order_by("pk")
        )
        target_user = {account.pk: account for account in accounts}.get(params.user_id)
        if target_user is None or not targets.filter(id=target_user.id).exists():
            return ToolResult.error("User not found.", error_code="NOT_FOUND")

        # Prevent changing own role to a lower level
        if target_user.id == actor.id:
            return ToolResult.error(
                "You cannot change your own role.",
                error_code="VALIDATION_ERROR",
            )

        target_org_level = target_membership_level(target_user, org)
        if not can_manage_member(
            actor, target_user, org, target_level=target_org_level
        ):
            if target_org_level >= Level.OWNER:
                return ToolResult.error(
                    "Only Owners can modify another Owner's role.",
                    error_code="PERMISSION_DENIED",
                )
            return ToolResult.error(
                "Only Owners can modify another Admin's role.",
                error_code="PERMISSION_DENIED",
            )

        if params.level == "org":
            if params.new_role not in _ORG_ROLES:
                return ToolResult.error(
                    f"Invalid role '{params.new_role}'. Must be one of: "
                    f"{', '.join(_ORG_ROLES)}.",
                    error_code="VALIDATION_ERROR",
                )
            old_role = Level.to_org_string(target_org_level)
            changes = _apply_org_level(
                org, actor, target_user, Level.from_string(params.new_role)
            )
            _record_role_change(org, actor, target_user, changes)

            info = key_value_block(
                [
                    ("User", f"{target_user.name} ({target_user.email})"),
                    ("Level", "Organization"),
                    ("Previous Role", old_role or "—"),
                    ("New Role", params.new_role),
                ]
            )
            content = section("Role Updated", info)

            return ToolResult(
                content=content,
                data={
                    "user_id": str(target_user.id),
                    "level": "org",
                    "old_role": old_role,
                    "new_role": params.new_role,
                },
            )

        elif params.level == "workspace":
            if not params.workspace_id:
                return ToolResult.error(
                    "workspace_id is required when level='workspace'",
                    error_code="VALIDATION_ERROR",
                )

            try:
                workspace = Workspace.objects.get(
                    id=params.workspace_id, organization=org, is_active=True
                )
            except Workspace.DoesNotExist:
                return ToolResult.not_found("Workspace", str(params.workspace_id))

            workspace_name = workspace.display_name or workspace.name
            ws_role = Level.normalize_ws_role(params.new_role)
            if ws_role not in _WORKSPACE_ROLES:
                return ToolResult.error(
                    f"Invalid role '{params.new_role}'. Must be one of: "
                    f"{', '.join(_WORKSPACE_ROLES)}.",
                    error_code="VALIDATION_ERROR",
                )
            membership = WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace, user=target_user, is_active=True
            ).first()
            if membership is None:
                return ToolResult.error(
                    f"User {target_user.email} is not a member of workspace '{workspace_name}'.",
                    error_code="NOT_FOUND",
                )
            old_role = membership.role
            changes, refused = _apply(
                org,
                actor,
                target_user,
                ws_level=Level.from_string(ws_role),
                workspace_id=workspace.id,
            )
            if refused is not None:
                return refused
            _record_role_change(org, actor, target_user, changes)

            info = key_value_block(
                [
                    ("User", f"{target_user.name} ({target_user.email})"),
                    ("Level", "Workspace"),
                    ("Workspace", f"{workspace_name} (`{workspace.id}`)"),
                    ("Previous Role", old_role or "—"),
                    ("New Role", params.new_role),
                ]
            )
            content = section("Role Updated", info)

            return ToolResult(
                content=content,
                data={
                    "user_id": str(target_user.id),
                    "level": "workspace",
                    "workspace_id": str(workspace.id),
                    "old_role": old_role,
                    "new_role": params.new_role,
                },
            )

        else:
            return ToolResult.error(
                f"Invalid level '{params.level}'. Must be 'org' or 'workspace'.",
                error_code="VALIDATION_ERROR",
            )
