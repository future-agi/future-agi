from typing import Optional

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import format_datetime, key_value_block, section
from ai_tools.registry import register_tool


class CreateWorkspaceInput(PydanticBaseModel):
    name: str = Field(description="Name for the new workspace")
    description: Optional[str] = Field(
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
    # The only free text in the content is the name and description this call
    # was given. The organization is named by id: members write its name.
    first_party_output = True
    # The workspace name it writes is shown to the model as account data by
    # whoami, list_workspaces and get_workspace, and in Falcon's own prompt,
    # so it is withheld whenever saved memories and skills are.
    persists_text = True
    replays_into_assistant = True

    def execute(self, params: CreateWorkspaceInput, context: ToolContext) -> ToolResult:
        from django.db import IntegrityError

        from accounts.models.workspace import OrganizationRoles, Workspace
        from accounts.services.organization_access import is_organization_admin

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to create workspaces. "
                "Only Owner or Admin roles can create workspaces.",
                error_code="PERMISSION_DENIED",
            )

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

            WorkspaceMembership.no_workspace_objects.create(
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
                ("Name", params.name),
                ("Description", params.description or "—"),
                ("Organization", f"`{org.id}`"),
                ("Created By", actor.email),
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
