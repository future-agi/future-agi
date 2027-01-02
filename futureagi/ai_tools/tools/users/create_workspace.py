from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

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
    # Falcon asks first where the chat holds text from outside.
    mutating = True

    def execute(self, params: CreateWorkspaceInput, context: ToolContext) -> ToolResult:
        from django.db import IntegrityError, transaction

        from accounts.models.workspace import OrganizationRoles, Workspace
        from accounts.services.organization_access import is_organization_admin
        from accounts.views.workspace import (
            WORKSPACE_NAME_MAX_LENGTH,
            WORKSPACE_NAME_TOO_LONG,
            enforce_workspace_plan_limit,
        )
        from tfc.ee_gating import FeatureUnavailable

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to create workspaces. "
                "Only Owner or Admin roles can create workspaces.",
                error_code="PERMISSION_DENIED",
            )

        name = params.name.strip()
        if not name:
            return ToolResult.validation_error("Workspace name cannot be blank.")
        if len(name) > WORKSPACE_NAME_MAX_LENGTH:
            return ToolResult.validation_error(f"{WORKSPACE_NAME_TOO_LONG}.")
        name_in_use = ToolResult.error(
            f"A workspace with the name '{name}' already exists in this organization.",
            error_code="VALIDATION_ERROR",
        )

        try:
            with transaction.atomic():
                # Refuse past the plan / contract workspace limit (Cloud only);
                # holds the org row lock until the workspace is created.
                enforce_workspace_plan_limit(org)

                workspace = Workspace(
                    name=name,
                    display_name=name,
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
        except FeatureUnavailable as exc:
            return ToolResult.error(
                str(exc.detail),
                data=exc.metadata or None,
                error_code=exc.error_code,
            )
        except IntegrityError:
            return name_in_use

        info = key_value_block(
            [
                ("Workspace ID", f"`{workspace.id}`"),
                ("Name", workspace.display_name),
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
                "name": workspace.display_name,
                "description": workspace.description,
                "organization_id": str(org.id),
            },
        )
