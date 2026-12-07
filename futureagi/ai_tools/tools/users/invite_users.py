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
        "Invites people to the organization and the specified workspaces. An "
        "address that is not an active member here gets a pending invite and "
        "an invite email; the person joins when they accept it. An active "
        "member is added to the specified workspaces. Requires admin "
        "permissions."
    )
    category = "users"
    input_model = InviteUsersInput

    def execute(self, params: InviteUsersInput, context: ToolContext) -> ToolResult:
        from django.db import transaction

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import OrganizationRoles, Workspace
        from accounts.services.address_invite import (
            classify_addresses,
            normalise_email,
            unique_addresses,
        )
        from accounts.services.invite_grants import (
            InviteGrantRefused,
            check_pending_invite_grant,
            reinvite_operation,
        )
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.utils import live_pending_invite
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

        workspace_list = list(workspaces)
        if not workspace_list:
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
        org_role = None
        if role in [r.value for r in organization_level_roles]:
            # An invite grants at most the inviter's own organization level.
            if not can_invite_at_level(
                membership_level(inviter, org), Level.STRING_TO_LEVEL[role]
            ):
                return ToolResult.error(
                    "You can't invite someone with a role above your own.",
                    error_code="PERMISSION_DENIED",
                )
            org_role = role
            workspace_role = RoleMapping.get_workspace_role(role)
        else:
            workspace_role = role
        try:
            ws_level = Level.from_string(Level.normalize_ws_role(workspace_role))
        except (TypeError, ValueError):
            return ToolResult.error(
                f"Unknown role: {role}", error_code="VALIDATION_ERROR"
            )
        # A workspace-only role invites at the Viewer organization level, as
        # every other invite path does (``persist_pending_org_invite``).
        org_level = Level.from_string(org_role) if org_role else Level.VIEWER
        workspace_levels = {str(workspace.id): ws_level for workspace in workspace_list}

        emails = unique_addresses(params.emails)
        own_address = normalise_email(inviter.email)
        targets = classify_addresses(
            emails, org, [workspace.id for workspace in workspace_list]
        )

        results = []
        errors = []

        # Every pending invite the call would write is checked first, as the
        # organization invite endpoint checks it: one refusal refuses the
        # call before anything is written.
        try:
            for email in emails:
                if email == own_address or targets[email].is_member:
                    continue
                live = live_pending_invite(org, email)
                check_pending_invite_grant(
                    inviter,
                    org,
                    operation=reinvite_operation(live, org_level, workspace_levels),
                    org_level=org_level,
                    workspace_levels=workspace_levels,
                    existing_invite=live,
                )
        except InviteGrantRefused as exc:
            return ToolResult.error(exc.message, error_code="PERMISSION_DENIED")

        for email in emails:
            if email == own_address:
                errors.append(
                    {"email": email, "error": get_error_message("CANNOT_INVITE_SELF")}
                )
                continue
            target = targets[email]
            try:
                with transaction.atomic():
                    if target.is_member:
                        # An active member here: the requested workspaces are
                        # added. The account row is locked first and the
                        # membership read again under it, so a removal
                        # committed since is seen and not undone.
                        target.account.lock_row()
                        rows_here = OrganizationMembership._base_manager.filter(
                            user=target.account, organization=org
                        )
                        live_row = rows_here.filter(is_active=True, deleted=False)
                        if rows_here.exists() and not live_row.exists():
                            errors.append(
                                {
                                    "email": email,
                                    "error": (
                                        "This person has no active membership "
                                        "here. Send an invite from Members, or "
                                        "reactivate them."
                                    ),
                                }
                            )
                            continue
                        ws_added = self._add_member_workspaces(
                            target.account, workspace_list, workspace_role, inviter
                        )
                        results.append(
                            {
                                "email": email,
                                "status": "existing",
                                "workspaces": ws_added,
                                "role": workspace_role,
                            }
                        )
                        continue

                    refusal = self._invite_address(
                        org,
                        inviter,
                        email,
                        target.account,
                        org_role=org_role,
                        org_level=org_level,
                        workspace_role=workspace_role,
                        workspace_levels=workspace_levels,
                        workspaces=workspace_list,
                    )
                    if refusal is not None:
                        errors.append({"email": email, "error": refusal})
                        continue
                    results.append(
                        {
                            "email": email,
                            "status": "invited",
                            "workspaces": [w.name for w in workspace_list],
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

    @staticmethod
    def _invite_address(
        org,
        inviter,
        email,
        account,
        *,
        org_role,
        org_level,
        workspace_role,
        workspace_levels,
        workspaces,
    ):
        """Write the pending invite for an address that is not an active
        member here, as the organization invite endpoint does, and queue its
        delivery after commit. Returns an error message, or None.

        No account is created or turned on, and no membership row is
        written: the invitee's accept of the invite writes and turns on the
        rows. The delivery task sends the address the link bound to this
        invite, creating the inactive account a new address needs for it
        (``deliver_address_invite``). Lock order: the account row, then the
        invite row (``persist_pending_org_invite``); no membership row is
        taken.
        """
        from accounts.services.address_invite import enqueue_invite_delivery
        from accounts.services.invite_grants import may_overwrite_invite
        from accounts.utils import (
            live_pending_invite,
            persist_pending_org_invite,
            refresh_pending_invite_expiration,
        )
        from tfc.utils.error_codes import get_error_message

        if account is not None:
            account.lock_row()
            account.refresh_from_db()
            if account.is_deactivated:
                # Comes back only through Reactivate; nothing is written.
                return get_error_message("CANNOT_INVITE_ADDRESS")
        live = live_pending_invite(org, email)
        if live is not None and not may_overwrite_invite(
            inviter, org, live, org_level, workspace_levels
        ):
            # A resend: the live invite keeps the workspaces and levels it
            # offers, and is refreshed.
            refresh_pending_invite_expiration(org, email, resent_by=inviter)
        else:
            persist_pending_org_invite(
                organization=org,
                target_email=email,
                org_role=org_role,
                workspace_role=workspace_role,
                workspaces=workspaces,
                invited_by=inviter,
            )
        enqueue_invite_delivery(
            organization=org,
            email=email,
            invited_by=inviter,
            workspace_id=workspaces[0].id,
        )
        return None

    @staticmethod
    def _add_member_workspaces(member, workspaces, workspace_role, inviter):
        """Add an active member to ``workspaces`` at ``workspace_role``."""
        from accounts.models.workspace import WorkspaceMembership

        ws_added = []
        for workspace in workspaces:
            # Check for soft-deleted membership
            existing_deleted = WorkspaceMembership.all_objects.filter(
                workspace=workspace,
                user=member,
                deleted=True,
            ).first()

            if existing_deleted:
                existing_deleted.deleted = False
                existing_deleted.is_active = True
                existing_deleted.role = workspace_role
                existing_deleted.invited_by = inviter
                existing_deleted.save()
            else:
                membership, created = (
                    WorkspaceMembership.no_workspace_objects.get_or_create(
                        workspace=workspace,
                        user=member,
                        defaults={
                            "role": workspace_role,
                            "invited_by": inviter,
                            "is_active": True,
                        },
                    )
                )
                if not created:
                    membership.role = workspace_role
                    membership.save()

            ws_added.append(workspace.name)
        return ws_added
