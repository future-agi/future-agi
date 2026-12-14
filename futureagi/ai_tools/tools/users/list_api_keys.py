from typing import Optional

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import (
    format_datetime,
    format_status,
    format_uuid,
    markdown_table,
    section,
)
from ai_tools.registry import register_tool


class ListApiKeysInput(PydanticBaseModel):
    key_type: Optional[str] = Field(
        default=None,
        description="Filter by key type: 'system', 'user', or 'mcp'",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Max results to return")


@register_tool
class ListApiKeysTool(BaseTool):
    name = "list_api_keys"
    description = (
        "Lists API keys for the current organization. Shows key prefix (masked), "
        "type, associated workspace, creation date, and enabled status. "
        "Requires Owner or Admin permissions."
    )
    category = "users"
    input_model = ListApiKeysInput

    def execute(self, params: ListApiKeysInput, context: ToolContext) -> ToolResult:
        from accounts.models.user import OrgApiKey
        from accounts.services.organization_access import is_organization_admin

        org = context.organization
        actor = context.user

        if not is_organization_admin(actor, org):
            return ToolResult.error(
                "You do not have permission to list API keys. "
                "Only Owner or Admin roles can list API keys.",
                error_code="PERMISSION_DENIED",
            )

        # Sandbox ingest keys and the platform's own emit keys belong to the
        # platform, so they are never listed, whatever ``key_type`` asks for.
        qs = (
            OrgApiKey.no_workspace_objects.filter(organization=org)
            .exclude(type__in=("ingest", "platform_emit"))
            .order_by("-created_at")
        )

        if params.key_type:
            qs = qs.filter(type=params.key_type.lower())

        total = qs.count()
        keys = qs[: params.limit]

        rows = []
        data_list = []
        for key in keys:
            # Mask the API key, only show first 8 chars
            masked_key = f"{key.api_key[:8]}..." if key.api_key else "—"
            if key.is_expired:
                status = "expired"
            else:
                status = "active" if key.enabled else "inactive"
            workspace_name = key.workspace.name if key.workspace else "—"
            user_email = key.user.email if key.user else "—"

            rows.append(
                [
                    format_uuid(key.id),
                    key.name or "—",
                    key.type,
                    masked_key,
                    workspace_name,
                    user_email,
                    format_status(status),
                    format_datetime(key.created_at),
                ]
            )
            data_list.append(
                {
                    "id": str(key.id),
                    "name": key.name,
                    "type": key.type,
                    "key_prefix": masked_key,
                    "workspace": workspace_name,
                    "user": user_email,
                    "enabled": key.enabled,
                    "expires_at": (
                        key.expires_at.isoformat() if key.expires_at else None
                    ),
                }
            )

        table = markdown_table(
            [
                "ID",
                "Name",
                "Type",
                "Key Prefix",
                "Workspace",
                "User",
                "Status",
                "Created",
            ],
            rows,
        )

        filter_desc = ""
        if params.key_type:
            filter_desc = f" (type: {params.key_type})"

        content = section(
            f"API Keys ({total}){filter_desc}",
            f"Organization: **{org.display_name or org.name}**\n\n{table}",
        )

        return ToolResult(content=content, data={"api_keys": data_list, "total": total})
