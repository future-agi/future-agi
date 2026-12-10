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
        "Generates a new API key for the organization. Returns the key ID and a "
        "masked key prefix. The full API key and secret are shown once, directly "
        "to the user, and are not available to the assistant. "
        "Requires Owner or Admin permissions."
    )
    category = "users"
    input_model = CreateApiKeyInput

    def execute(self, params: CreateApiKeyInput, context: ToolContext) -> ToolResult:
        from django.db import IntegrityError

        from accounts.models.user import OrgApiKey
        from accounts.services.organization_access import is_organization_admin

        org = context.organization
        actor = context.user

        if context.support_session:
            return ToolResult.error(
                "Sign in to the web app yourself to create API keys; a session "
                "started by support cannot.",
                error_code="PERMISSION_DENIED",
            )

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

        # The model and the saved conversation only see the key ID and a masked
        # prefix. The full pair goes to the creator once, as a live display.
        key_prefix = f"{api_key.api_key[:8]}..."
        summary_rows = [
            ("Key ID", f"`{api_key.id}`"),
            ("Name", api_key.name),
            ("Type", api_key.type),
            ("Key Prefix", f"`{key_prefix}`"),
            ("Workspace", context.workspace.name),
            ("Created By", f"{actor.name} ({actor.email})"),
        ]
        content = section(
            "API Key Created",
            key_value_block(
                summary_rows
                + [
                    (
                        "Note",
                        "The full API key and secret key were shown to the user "
                        "once in the tool result. They are not available here "
                        "and cannot be shown again.",
                    ),
                ]
            ),
        )
        one_time_display = section(
            "API Key Created",
            key_value_block(
                summary_rows
                + [
                    ("API Key", f"`{api_key.api_key}`"),
                    ("Secret Key", f"`{api_key.secret_key}`"),
                    (
                        "IMPORTANT",
                        "Save these credentials now. They are shown only once "
                        "and are not kept in this conversation.",
                    ),
                ]
            ),
        )

        return ToolResult(
            content=content,
            data={
                "key_id": str(api_key.id),
                "name": api_key.name,
                "type": api_key.type,
                "key_prefix": key_prefix,
            },
            one_time_display=one_time_display,
        )
