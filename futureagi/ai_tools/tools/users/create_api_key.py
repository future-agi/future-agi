from typing import Optional

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool


class CreateApiKeyInput(PydanticBaseModel):
    name: Optional[str] = Field(
        default=None, description="Optional name/label for the API key"
    )
    key_type: str = Field(
        default="user",
        description="Type of API key: 'system', 'user', or 'mcp'",
    )


@register_tool
class CreateApiKeyTool(BaseTool):
    name = "create_api_key"
    description = (
        "Generates a new API key for the organization. Returns the full API key "
        "and secret - these are only shown once and cannot be retrieved later. "
        "Requires Owner or Admin permissions."
    )
    category = "users"
    input_model = CreateApiKeyInput
    grants_access = True
    # The only free text in the content is the key name this call was given.
    # The workspace is named by id: workspace names are written by members.
    first_party_output = True

    def execute(self, params: CreateApiKeyInput, context: ToolContext) -> ToolResult:
        from django.db import IntegrityError

        from accounts.models.user import OrgApiKey
        from accounts.services.organization_access import is_organization_admin

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to create API keys. "
                "Only Owner or Admin roles can create API keys.",
                error_code="PERMISSION_DENIED",
            )

        # Validate key type
        valid_types = ["system", "user", "mcp"]
        if params.key_type not in valid_types:
            return ToolResult.error(
                f"Invalid key_type '{params.key_type}'. Must be one of: {', '.join(valid_types)}",
                error_code="VALIDATION_ERROR",
            )

        try:
            api_key = OrgApiKey(
                name=params.name or f"{params.key_type}_key",
                organization=org,
                type=params.key_type,
                user=actor,
                workspace=context.workspace,
                enabled=True,
            )
            api_key.save()
        except IntegrityError:
            return ToolResult.error(
                f"A {params.key_type} API key already exists for this organization. "
                "Only one system API key is allowed per organization.",
                error_code="VALIDATION_ERROR",
            )

        info = key_value_block(
            [
                ("Key ID", f"`{api_key.id}`"),
                ("Name", api_key.name),
                ("Type", api_key.type),
                ("API Key", f"`{api_key.api_key}`"),
                ("Secret Key", f"`{api_key.secret_key}`"),
                ("Workspace", f"`{context.workspace.id}`"),
                ("Created By", actor.email),
                (
                    "IMPORTANT",
                    "Save these credentials now. The secret key cannot be retrieved later.",
                ),
            ]
        )
        content = section("API Key Created", info)

        return ToolResult(
            content=content,
            data={
                "key_id": str(api_key.id),
                "name": api_key.name,
                "type": api_key.type,
                "api_key": api_key.api_key,
                "secret_key": api_key.secret_key,
            },
        )
