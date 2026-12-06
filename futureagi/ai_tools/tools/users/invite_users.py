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

        from accounts.models.user import User
        from accounts.models.workspace import (
            OrganizationRoles,
            Workspace,
            WorkspaceMembership,
        )
        from accounts.services.member_role_service import (
            actor_outranks_pending_invites,
            assign_pending_workspace_seat,
            invalidate_invite_links_after_raise,
            pending_invite_grants,
            pending_workspace_invitee_rows,
            record_invite_editor,
            set_member_workspace_role,
        )
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.utils import generate_password
        from accounts.views.workspace_management import lock_pending_invites
        from tfc.constants.levels import Level
        from tfc.constants.roles import RoleMapping
        from tfc.permissions.utils import can_invite_at_level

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

        role = params.role
        if role in [r.value for r in organization_level_roles]:
            # An invite grants at most the inviter's own organization level.
            if not can_invite_at_level(
                membership_level(inviter, org), Level.STRING_TO_LEVEL[role]
            ):
                return ToolResult.error(
                    "You can't invite someone with a role above your own.",
                    error_code="PERMISSION_DENIED",
                )
            workspace_role = RoleMapping.get_workspace_role(role)
        else:
            workspace_role = Level.normalize_ws_role(role)
            if workspace_role not in Level.LEVEL_TO_WS_ROLE.values():
                return ToolResult.validation_error("Invalid workspace role.")
        workspace_level = Level.from_string(workspace_role)

        results = []
        errors = []

        for email in params.emails:
            email = email.lower().strip()
            try:
                with transaction.atomic():
                    # Check if user exists in organization. The account is
                    # locked first, as the accept view locks it, and held
                    # through the link reset below.
                    try:
                        target_user = User.objects.select_for_update(no_key=True).get(
                            email=email, organization=org
                        )
                        status = "existing"
                        # A deactivated account comes back only through
                        # Reactivate; nothing has been written for it here.
                        if target_user.is_deactivated:
                            errors.append(
                                {
                                    "email": email,
                                    "error": "Account is deactivated",
                                }
                            )
                            continue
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

                    # Then the target's pending invites, in pk order, before
                    # any org row or seat; the later reads of them re-lock
                    # rows already held.
                    lock_pending_invites(org, [target_user.email])
                    grants_before = pending_invite_grants(org, target_user)
                    waiting = pending_workspace_invitee_rows(
                        org, [target_user.email.lower()], user_ids=[target_user.pk]
                    )
                    locked_seats = (
                        WorkspaceMembership._base_manager.select_for_update()
                        .filter(workspace__in=workspaces, user=target_user)
                        .order_by("pk")
                    )
                    seats = {seat.workspace_id: seat for seat in locked_seats}
                    # A pending invite is changed only by an actor ranked
                    # above it. Raised, so this address's savepoint, a new
                    # account included, is rolled back.
                    if not actor_outranks_pending_invites(
                        organization=org,
                        actor_level=membership_level(inviter, org),
                        target_user=target_user,
                    ):
                        raise PermissionError(
                            "Pending invite is ranked at or above your role"
                        )

                    # Add to workspaces
                    ws_added = []
                    for workspace in workspaces:
                        if waiting:
                            # A pending invitee's seat is recorded inactive,
                            # with the invite's entry for this workspace;
                            # accepting the invite activates it.
                            assign_pending_workspace_seat(
                                org_membership=waiting[0],
                                workspace=workspace,
                                seat=seats.get(workspace.pk),
                                level=workspace_level,
                                actor=inviter,
                            )
                            ws_added.append(workspace.name)
                            continue

                        # Check for soft-deleted membership
                        existing_deleted = WorkspaceMembership.all_objects.filter(
                            workspace=workspace,
                            user=target_user,
                            deleted=True,
                        ).first()

                        if existing_deleted:
                            existing_deleted.deleted = False
                            existing_deleted.is_active = True
                            existing_deleted.invited_by = inviter
                            membership, created = existing_deleted, False
                        else:
                            membership, created = (
                                WorkspaceMembership.no_workspace_objects.get_or_create(
                                    workspace=workspace,
                                    user=target_user,
                                    defaults={
                                        "role": workspace_role,
                                        "level": workspace_level,
                                        "invited_by": inviter,
                                        "is_active": True,
                                    },
                                )
                            )
                        if not created:
                            set_member_workspace_role(
                                organization=org,
                                target_user=target_user,
                                membership=membership,
                                role=workspace_role,
                                level=workspace_level,
                            )

                        ws_added.append(workspace.name)

                    # A raise makes accept links sent before it unusable; the
                    # invitee is sent a new one, from this inviter, on commit.
                    if invalidate_invite_links_after_raise(
                        organization=org,
                        target_user=target_user,
                        before=grants_before,
                        resend_from=inviter,
                    ):
                        record_invite_editor(
                            organization=org, target_user=target_user, actor=inviter
                        )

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
