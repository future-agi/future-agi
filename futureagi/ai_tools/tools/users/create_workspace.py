from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from accounts.services.hard_erase_issuance_entry import tool_issuance_entry
from accounts.services.identity_issuance import issue_membership
from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import format_datetime, key_value_block, section
from ai_tools.registry import register_tool


class CreateWorkspaceInput(PydanticBaseModel):
    name: str = Field(description="Name for the new workspace")
    description: str | None = Field(
        default=None, description="Optional description for the workspace"
    )


@register_tool
class CreateWorkspaceTool(BaseTool):
    name = "create_workspace"
    description = (
        "Creates a new workspace in the current organization. "
        "Requires Owner or Admin permissions."
    )
    category = "users"
    input_model = CreateWorkspaceInput

    @tool_issuance_entry
    def execute(self, params: CreateWorkspaceInput, context: ToolContext) -> ToolResult:
        from django.db import IntegrityError

        from accounts.models.workspace import OrganizationRoles, Workspace
        from accounts.utils import resolve_org_role

        org = context.organization
        actor = context.user

        # Permission check: the live membership in this organization decides,
        # not the account's organization_role.
        if resolve_org_role(actor, org) not in [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
        ]:
            return ToolResult.error(
                "You do not have permission to create workspaces. "
                "Only Owner or Admin roles can create workspaces.",
                error_code="PERMISSION_DENIED",
            )

        if not params.name.strip():
            return ToolResult.validation_error("Workspace name cannot be blank.")

        try:
            workspace = Workspace(
                name=params.name,
                display_name=params.name,
                description=params.description or "",
                organization=org,
                created_by=actor,
                is_active=True,
                is_default=False,
            )
            workspace.save()

            # Add creator as workspace admin (matches WorkspaceManagementView.post behavior)
            from accounts.models.workspace import WorkspaceMembership

            issue_membership(
                WorkspaceMembership.no_workspace_objects,
                "create",
                workspace=workspace,
                user=actor,
                role=OrganizationRoles.WORKSPACE_ADMIN,
                invited_by=actor,
            )
        except IntegrityError:
            return ToolResult.error(
                f"A workspace with the name '{params.name}' already exists in this organization.",
                error_code="VALIDATION_ERROR",
            )

        info = key_value_block(
            [
                ("Workspace ID", f"`{workspace.id}`"),
                ("Name", workspace.name),
                ("Description", workspace.description or "—"),
                ("Organization", org.display_name or org.name),
                ("Created By", f"{actor.name} ({actor.email})"),
                ("Created", format_datetime(workspace.created_at)),
            ]
        )
        content = section("Workspace Created", info)

        return ToolResult(
            content=content,
            data={
                "workspace_id": str(workspace.id),
                "name": workspace.name,
                "description": workspace.description,
                "organization_id": str(org.id),
            },
        )
