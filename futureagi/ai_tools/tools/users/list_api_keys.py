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
        "type, associated workspace, creation date, and enabled status."
    )
    category = "users"
    input_model = ListApiKeysInput

    def execute(self, params: ListApiKeysInput, context: ToolContext) -> ToolResult:
        from django.db.models import Q

        from accounts.models.user import OrgApiKey
        from tfc.constants.levels import Level
        from tfc.permissions.utils import is_read_only_user, viewer_denied_message
        from tfc.utils.base_model import workspace_scope_q

        actor = context.user
        org = context.organization
        workspace = context.workspace

        if (
            org is None
            or actor is None
            or not getattr(actor, "is_authenticated", False)
        ):
            return ToolResult.permission_denied(viewer_denied_message("see API keys"))

        if workspace is not None:
            if (
                workspace.organization_id != org.id
                or workspace.deleted
                or not workspace.is_active
                or is_read_only_user(actor, workspace)
            ):
                return ToolResult.permission_denied(
                    viewer_denied_message("see API keys")
                )
        else:
            org_level = actor.get_membership_level(org)
            if org_level is None or org_level < Level.MEMBER:
                return ToolResult.permission_denied(
                    viewer_denied_message("see API keys")
                )
            if not actor.has_global_workspace_access(org):
                return ToolResult.permission_denied(
                    "Ask an admin to add you to a workspace."
                )

        # Sandbox ingest keys and the platform's own emit keys belong to the
        # platform, so they are never listed, whatever ``key_type`` asks for.
        # Ordinary keys follow the active workspace's visibility rules, matching
        # REST, while coding-agent keys stay organization-wide so they remain
        # discoverable and revocable from any workspace.
        qs = OrgApiKey.no_workspace_objects.filter(
            organization=org,
            deleted=False,
        ).exclude(type__in=("ingest", "platform_emit"))

        if workspace is not None:
            qs = qs.filter(
                workspace_scope_q(OrgApiKey, workspace) | Q(type="coding_agent")
            )

        qs = qs.select_related("workspace", "user").order_by("-created_at")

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
