from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class UpdateWorkspaceInput(PydanticBaseModel):
    workspace_id: UUID = Field(description="UUID of the workspace to update")
    name: str | None = Field(default=None, description="New name for the workspace")
    description: str | None = Field(
        default=None, description="New description for the workspace"
    )


@register_tool
class UpdateWorkspaceTool(BaseTool):
    name = "update_workspace"
    description = (
        "Updates a workspace's name and/or description. "
        "Requires Owner or Admin permissions."
    )
    category = "users"
    input_model = UpdateWorkspaceInput
    # Falcon asks first where the chat holds text from outside.
    mutating = True

    def execute(self, params: UpdateWorkspaceInput, context: ToolContext) -> ToolResult:
        from accounts.models.workspace import Workspace
        from accounts.services.organization_access import is_organization_admin
        from accounts.views.workspace import (
            WORKSPACE_NAME_MAX_LENGTH,
            WORKSPACE_NAME_TOO_LONG,
        )

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to update workspaces. "
                "Only Owner or Admin roles can update workspaces.",
                error_code="PERMISSION_DENIED",
            )

        try:
            workspace = Workspace.objects.get(
                id=params.workspace_id, organization=org, is_active=True
            )
        except Workspace.DoesNotExist:
            return ToolResult.not_found("Workspace", str(params.workspace_id))

        if params.name is None and params.description is None:
            return ToolResult.error(
                "At least one of 'name' or 'description' must be provided.",
                error_code="VALIDATION_ERROR",
            )

        changes = []
        if params.name is not None:
            # As the settings page: a rename changes the shown name only.
            new_name = params.name.strip()
            if not new_name:
                return ToolResult.validation_error("Workspace name cannot be blank.")
            if len(new_name) > WORKSPACE_NAME_MAX_LENGTH:
                return ToolResult.validation_error(f"{WORKSPACE_NAME_TOO_LONG}.")
            old_name = workspace.display_name or workspace.name
            workspace.display_name = new_name
            changes.append(("Name", f"{old_name} -> {new_name}"))

        if params.description is not None:
            old_desc = workspace.description or "—"
            workspace.description = params.description
            changes.append(
                ("Description", f"{old_desc} -> {params.description or '—'}")
            )

        workspace.save()

        info = key_value_block(
            [
                ("Workspace ID", f"`{workspace.id}`"),
                ("Name", workspace.display_name),
                ("Description", workspace.description or "—"),
            ]
            + changes
        )
        content = section("Workspace Updated", info)

        return ToolResult(
            content=content,
            data={
                "workspace_id": str(workspace.id),
                "name": workspace.display_name,
                "description": workspace.description,
                "changes": [{"field": c[0], "detail": c[1]} for c in changes],
            },
        )
