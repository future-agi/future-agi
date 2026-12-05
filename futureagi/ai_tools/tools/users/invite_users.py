import re
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import markdown_table, section
from ai_tools.registry import register_tool


class InviteUsersInput(PydanticBaseModel):
    emails: List[str] = Field(description="List of email addresses to invite")
    role: str = Field(
        default="workspace_member",
        description=(
            "Role to assign. Organization-level: Owner, Admin, Member, Viewer. "
            "Workspace-level: workspace_admin, workspace_member, workspace_viewer."
        ),
    )
    workspace_ids: Optional[List[UUID]] = Field(
        default=None,
        description=(
            "List of workspace UUIDs to add users to. "
            "If not provided, users are added to the current workspace."
        ),
    )


def _may_replace_pending_invite(actor, actor_level, invite):
    """Whether the actor may change a pending invite someone else may have
    sent. These are the level and seat parts of the rule a pending change sets
    for Members page inviters below org Admin (it also checks the recorded
    inviter's rank, which this tool does not), applied here to every inviter.
    The invite's organization level is below the actor's (or is Viewer, on an
    invite the actor sent),
    and the actor could grant each of its workspace seats, at a level below
    their own there. The actor is an organization Admin or Owner here, so
    their level in every workspace of the organization is the higher of that
    and Workspace Admin, as access checks resolve it."""
    from tfc.constants.levels import Level

    reaches_level = invite.level < actor_level or (
        invite.invited_by_id == actor.id and invite.level == Level.VIEWER
    )
    if not reaches_level:
        return False
    entries = invite.workspace_access or []
    if not entries:
        return False
    actor_ws_level = max(actor_level, Level.WORKSPACE_ADMIN)
    return all(
        entry.get("level", Level.WORKSPACE_VIEWER) < actor_ws_level
        for entry in entries
    )


def _merged_workspace_access(pending_access, requested_access):
    """The pending invite's workspace seats plus the requested ones, at the
    higher of the two levels where both name a workspace."""
    from tfc.constants.levels import Level

    merged = {}
    for entry in list(pending_access or []) + list(requested_access):
        ws_id = str(entry.get("workspace_id"))
        level = entry.get("level", Level.WORKSPACE_VIEWER)
        merged[ws_id] = max(merged.get(ws_id, level), level)
    return [{"workspace_id": ws_id, "level": level} for ws_id, level in merged.items()]


@register_tool
class InviteUsersTool(BaseTool):
    name = "invite_users"
    description = (
        "Invites users to the organization and adds them to specified workspaces. "
        "Creates new user accounts for emails that don't exist yet, or adds existing "
        "users to the specified workspaces. Requires admin permissions."
    )
    category = "users"
    input_model = InviteUsersInput

    def execute(self, params: InviteUsersInput, context: ToolContext) -> ToolResult:
        from django.db import transaction

        from accounts.models.organization_invite import (
            InviteStatus,
            OrganizationInvite,
        )
        from accounts.models.organization_membership import OrganizationMembership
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
        from accounts.utils import (
            generate_password,
            persist_pending_org_invite,
            send_invite_email,
        )
        from tfc.constants.levels import Level
        from tfc.constants.roles import RoleMapping
        from tfc.permissions.utils import can_invite_at_level
        from tfc.utils.error_codes import get_error_message

        org = context.organization
        inviter = context.user

        if not is_organization_admin(inviter, org):
            return ToolResult.error(
                "You do not have permission to invite users. "
                "Only Owner or Admin roles can invite.",
                error_code="PERMISSION_DENIED",
            )

        # Validate emails
        email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
        invalid_emails = [e for e in params.emails if not re.match(email_pattern, e)]
        if invalid_emails:
            return ToolResult.error(
                f"Invalid email format: {', '.join(invalid_emails)}",
                error_code="VALIDATION_ERROR",
            )

        # Determine target workspaces
        if params.workspace_ids:
            workspaces = Workspace.objects.filter(
                id__in=params.workspace_ids,
                organization=org,
                is_active=True,
                deleted=False,
            )
            if workspaces.count() != len(params.workspace_ids):
                return ToolResult.error(
                    "Some workspace IDs were not found or don't belong to this organization.",
                    error_code="NOT_FOUND",
                )
        else:
            workspaces = Workspace.objects.filter(
                id=context.workspace.id, organization=org, is_active=True, deleted=False
            )

        if not workspaces.exists():
            return ToolResult.error(
                "No valid workspaces found for invitation.",
                error_code="VALIDATION_ERROR",
            )

        # Determine workspace role
        organization_level_roles = [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
            OrganizationRoles.MEMBER,
            OrganizationRoles.MEMBER_VIEW_ONLY,
        ]

        inviter_level = membership_level(inviter, org)
        role = params.role
        is_org_role = role in [r.value for r in organization_level_roles]
        if is_org_role:
            org_level = Level.STRING_TO_LEVEL[role]
            # An invite grants at most the inviter's own organization level.
            if not can_invite_at_level(inviter_level, org_level):
                return ToolResult.error(
                    "You can't invite someone with a role above your own.",
                    error_code="PERMISSION_DENIED",
                )
            workspace_role = RoleMapping.get_workspace_role(role)
        else:
            # The organization level used when the account has none yet.
            org_level = Level.MEMBER
            workspace_role = role

        results = []
        errors = []

        for email in params.emails:
            email = email.lower().strip()
            try:
                with transaction.atomic():
                    # Check if user exists in organization
                    try:
                        target_user = User.objects.get(email=email, organization=org)
                        status = "existing"
                    except User.DoesNotExist:
                        # Check if user exists in another org
                        existing_user = (
                            User.objects.filter(email=email, is_active=True)
                            .exclude(organization=org)
                            .first()
                        )
                        if existing_user:
                            errors.append(
                                {
                                    "email": email,
                                    "error": "User already exists in another organization",
                                }
                            )
                            continue

                        # Create new user
                        password = generate_password()
                        target_user = User.objects.create_user(
                            email=email,
                            password=password,
                            name=email.split("@")[0],
                            organization=org,
                            organization_role=(
                                role
                                if role in [r.value for r in organization_level_roles]
                                else OrganizationRoles.MEMBER
                            ),
                            invited_by=inviter,
                        )
                        status = "created"

                    # The account and its membership rows here are read
                    # locked, so a role change or removal running at the
                    # same time waits, or is seen, before the level below
                    # is worked out from them.
                    target_user = User.objects.select_for_update(
                        no_key=True
                    ).get(pk=target_user.pk)
                    list(
                        OrganizationMembership._base_manager.select_for_update()
                        .filter(user=target_user, organization=org)
                        .values_list("pk", flat=True)
                    )

                    if target_user.is_deactivated:
                        # As on the Members page, a deactivated account comes
                        # back only through Reactivate.
                        errors.append(
                            {
                                "email": email,
                                "error": get_error_message("CANNOT_INVITE_ADDRESS"),
                            }
                        )
                        continue

                    # As for a Members page invite, accept() writes the
                    # organization and workspace memberships. This invite
                    # never lowers the account's current organization
                    # level, read as access checks read it: the active
                    # membership, or the legacy organization_role of an
                    # account with no membership rows in this organization.
                    # An organization role can raise that level, up to the
                    # inviter's own level (checked above); a workspace-only
                    # role keeps it, or gives Member when there is none.
                    current_level = membership_level(target_user, org)
                    if is_org_role:
                        invite_level = max(org_level, current_level)
                    else:
                        invite_level = current_level or org_level

                    # Accepting writes the membership at that level, invited
                    # by this inviter. So the level, kept from an active
                    # membership or a legacy role, must be one the inviter
                    # could grant, as for a requested role; an Admin does
                    # not write an invite for an Owner. That address is
                    # refused, with nothing written.
                    if not can_invite_at_level(inviter_level, invite_level):
                        errors.append(
                            {
                                "email": email,
                                "error": (
                                    "This account's organization role is "
                                    "above what you can grant. Change it on "
                                    "the Members page."
                                ),
                            }
                        )
                        continue

                    requested_ws_level = Level.from_string(
                        Level.normalize_ws_role(workspace_role)
                    )
                    workspace_access = [
                        {"workspace_id": str(workspace.id), "level": requested_ws_level}
                        for workspace in workspaces
                    ]

                    # An invite already pending, for an account activated or
                    # not, may hold a higher level or other workspaces. It
                    # is changed only when the inviter could have sent it,
                    # and then keeps its higher level and every seat it
                    # offers, whether it stays pending or is accepted below.
                    pending_invite = (
                        OrganizationInvite.objects.select_for_update()
                        .filter(
                            organization=org,
                            target_email=email,
                            status=InviteStatus.PENDING,
                        )
                        .first()
                    )
                    if pending_invite:
                        if not _may_replace_pending_invite(
                            inviter, inviter_level, pending_invite
                        ):
                            errors.append(
                                {
                                    "email": email,
                                    "error": (
                                        "Already invited, with an invite "
                                        "you can't change here. Resend or "
                                        "change it on the Members page."
                                    ),
                                }
                            )
                            continue
                        invite_level = max(invite_level, pending_invite.level)
                        workspace_access = _merged_workspace_access(
                            pending_invite.workspace_access, workspace_access
                        )

                    # Nor does it lower a workspace seat the account holds,
                    # in any workspace the invite names, the requested ones
                    # and those of a pending invite merged in: each gets the
                    # higher of the invite's level and the current active
                    # seat's. This rule is the tool's own, applied here, not
                    # in accept(), which writes the invite's levels as given
                    # for every other caller.
                    seat_levels = {
                        str(seat.workspace_id): seat.level_or_legacy
                        for seat in WorkspaceMembership.no_workspace_objects.filter(
                            user=target_user,
                            workspace__organization=org,
                            is_active=True,
                        )
                    }
                    workspace_access = [
                        {
                            "workspace_id": entry["workspace_id"],
                            "level": max(
                                entry["level"],
                                seat_levels.get(entry["workspace_id"]) or 0,
                            ),
                        }
                        for entry in workspace_access
                    ]

                    invite = persist_pending_org_invite(
                        organization=org,
                        target_email=email,
                        org_role=Level.to_org_string(invite_level),
                        workspace_role=workspace_role,
                        workspaces=workspaces,
                        invited_by=inviter,
                        workspace_access=workspace_access,
                    )
                    invite.refresh_expiration()
                    if target_user.is_active:
                        invite.accept(target_user)
                    else:
                        # As a Members page resend does (its invite create
                        # does not refresh the expiry): a fresh expiry
                        # (above) and the invite email with the link.
                        # Accepting there adds the memberships.
                        send_invite_email(email, org, inviter)
                        status = "pending"

                    ws_added = [workspace.name for workspace in workspaces]

                    results.append(
                        {
                            "email": email,
                            "status": status,
                            "workspaces": ws_added,
                            "role": workspace_role,
                        }
                    )

            except Exception as e:
                errors.append({"email": email, "error": str(e)})

        # Build response
        rows = []
        for r in results:
            rows.append(
                [
                    r["email"],
                    r["status"],
                    r["role"],
                    ", ".join(r["workspaces"]),
                ]
            )

        table = markdown_table(["Email", "Status", "Role", "Workspaces"], rows)
        content = section(
            f"Invite Results ({len(results)} succeeded, {len(errors)} failed)", table
        )

        if errors:
            error_rows = [[e["email"], e["error"]] for e in errors]
            error_table = markdown_table(["Email", "Error"], error_rows)
            content += "\n\n" + section("Errors", error_table)

        return ToolResult(
            content=content,
            data={"results": results, "errors": errors},
        )
