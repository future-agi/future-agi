import re
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import markdown_table, section
from ai_tools.registry import register_tool
from ai_tools.tools.users._workspace_lookup import (
    find_workspace,
    organization_workspaces,
    workspace_by_name,
)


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
            "List of workspace UUIDs to add users to. If neither this nor "
            "workspace_names is given, users are added to the current workspace."
        ),
    )
    workspace_names: Optional[List[str]] = Field(
        default=None,
        description=(
            "Names of workspaces in this organization to add users to, as the "
            "person typed them (case is ignored). Can be combined with "
            "workspace_ids."
        ),
    )


@register_tool
class InviteUsersTool(BaseTool):
    name = "invite_users"
    description = (
        "Invites users to the organization and adds them to specified workspaces. "
        "Creates new user accounts for emails that don't exist yet, or adds existing "
        "users to the specified workspaces. Requires admin permissions. Name the "
        "workspaces by workspace_ids or workspace_names; with neither, the current "
        "workspace is used."
    )
    category = "users"
    input_model = InviteUsersInput
    grants_access = True
    # The content names workspaces by id, never by name.
    first_party_output = True

    def execute(self, params: InviteUsersInput, context: ToolContext) -> ToolResult:
        from django.db import transaction

        from accounts.models.user import User
        from accounts.models.workspace import OrganizationRoles, WorkspaceMembership
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.utils import generate_password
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

        # Determine target workspaces: by id, by name, or the current one.
        named = [name for name in params.workspace_names or [] if name.strip()]
        if params.workspace_ids or named:
            workspace_ids = set(params.workspace_ids or [])
            found = organization_workspaces(context).filter(id__in=workspace_ids)
            if found.count() != len(workspace_ids):
                return ToolResult.error(
                    "Some workspace IDs were not found or don't belong to this organization.",
                    error_code="NOT_FOUND",
                )
            for name in named:
                by_name = workspace_by_name(context, name)
                if isinstance(by_name, ToolResult):
                    return by_name
                workspace_ids.add(by_name.id)
            workspaces = organization_workspaces(context).filter(id__in=workspace_ids)
        else:
            current = find_workspace(context)
            if isinstance(current, ToolResult):
                return current
            workspaces = organization_workspaces(context).filter(id=current.id)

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

                    # Add to workspaces
                    ws_added = []
                    ws_added_ids = []
                    for workspace in workspaces:
                        # Check for soft-deleted membership
                        existing_deleted = WorkspaceMembership.all_objects.filter(
                            workspace=workspace,
                            user=target_user,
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
                                    user=target_user,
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
                        ws_added_ids.append(str(workspace.id))

                    results.append(
                        {
                            "email": email,
                            "status": status,
                            "workspaces": ws_added,
                            "workspace_ids": ws_added_ids,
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
                    ", ".join(f"`{ws_id}`" for ws_id in r["workspace_ids"]),
                ]
            )

        table = markdown_table(["Email", "Status", "Role", "Workspace IDs"], rows)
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
