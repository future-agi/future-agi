from ai_tools.base import BaseTool, EmptyInput, ToolContext, ToolResult
from ai_tools.formatting import (
    format_datetime,
    format_uuid,
    markdown_table,
    section,
)
from ai_tools.registry import register_tool


@register_tool
class ListOrganizationsTool(BaseTool):
    name = "list_organizations"
    description = (
        "Lists all organizations the current user has access to, including their "
        "primary organization and any organizations they have been invited to. "
        "A session signed in to a single organization lists only that one."
    )
    category = "users"
    input_model = EmptyInput

    def execute(self, params: EmptyInput, context: ToolContext) -> ToolResult:

        from accounts.models.organization_membership import OrganizationMembership

        user = context.user
        primary_org = user.organization
        # A session whose credential is bound to one organization lists only
        # that organization, as the organization picker does.
        scope_id = context.scoped_organization_id
        if (
            scope_id is not None
            and primary_org is not None
            and str(primary_org.id) != str(scope_id)
        ):
            primary_org = None

        rows = []
        data_list = []

        # Primary organization
        if primary_org:
            is_current = str(primary_org.id) == str(context.organization.id)
            current_marker = " (current)" if is_current else ""
            primary_role = (
                user.get_organization_role(primary_org)
                if hasattr(user, "get_organization_role")
                else user.organization_role
            )
            rows.append(
                [
                    format_uuid(primary_org.id),
                    f"{primary_org.display_name or primary_org.name}{current_marker}",
                    primary_role or "—",
                    "Primary",
                    format_datetime(primary_org.created_at),
                ]
            )
            data_list.append(
                {
                    "id": str(primary_org.id),
                    "name": primary_org.name,
                    "display_name": primary_org.display_name,
                    "role": primary_role,
                    "type": "primary",
                    "is_current": is_current,
                }
            )

        # Invited organizations
        invited_memberships = OrganizationMembership.objects.filter(
            user=user, is_active=True
        ).select_related("organization")
        if scope_id is not None:
            invited_memberships = invited_memberships.filter(organization_id=scope_id)

        for membership in invited_memberships:
            org = membership.organization
            # Skip if it's the same as primary org
            if primary_org and str(org.id) == str(primary_org.id):
                continue
            is_current = str(org.id) == str(context.organization.id)
            current_marker = " (current)" if is_current else ""
            invited_role = (
                user.get_organization_role(org)
                if hasattr(user, "get_organization_role")
                else membership.role
            )
            rows.append(
                [
                    format_uuid(org.id),
                    f"{org.display_name or org.name}{current_marker}",
                    invited_role or "—",
                    "Invited",
                    format_datetime(membership.joined_at),
                ]
            )
            data_list.append(
                {
                    "id": str(org.id),
                    "name": org.name,
                    "display_name": org.display_name,
                    "role": invited_role,
                    "type": "invited",
                    "is_current": is_current,
                }
            )

        table = markdown_table(["ID", "Name", "Role", "Type", "Joined"], rows)
        content = section(f"Organizations ({len(rows)})", table)

        return ToolResult(
            content=content, data={"organizations": data_list, "total": len(data_list)}
        )
