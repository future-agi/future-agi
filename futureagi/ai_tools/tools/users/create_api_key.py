from typing import Optional

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import section
from ai_tools.registry import register_tool


class CreateApiKeyInput(PydanticBaseModel):
    name: Optional[str] = Field(
        default=None, description="Optional name/label for the API key"
    )
    key_type: str = Field(
        default="user",
        description="Type of API key: 'system', 'user', or 'mcp'",
    )


API_KEYS_SETTINGS_PATH = "/dashboard/settings/api_keys"


@register_tool
class CreateApiKeyTool(BaseTool):
    name = "create_api_key"
    description = (
        "Explains how to create an API key from the app's Settings. "
        "Requires Owner or Admin permissions."
    )
    category = "users"
    input_model = CreateApiKeyInput

    def execute(self, params: CreateApiKeyInput, context: ToolContext) -> ToolResult:
        from accounts.services.organization_access import is_organization_admin

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to create API keys. "
                "Only Owner or Admin roles can create API keys.",
                error_code="PERMISSION_DENIED",
            )

        # A key is created from the app's own sign-in, not from a tool call:
        # the assistant acts on text it reads, and a key it shows would land
        # in the conversation.
        return ToolResult(
            content=section(
                "Create an API key",
                "API keys are created from the app: open Settings, then API Keys, "
                "and create the key there. Its secret is shown there once.",
            ),
            data={"settings_path": API_KEYS_SETTINGS_PATH},
        )
