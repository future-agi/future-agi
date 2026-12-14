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
from ai_tools.tools.users._membership import refuse_support_session

_ACCESS_DENIED_MESSAGE = "You do not have permission to see API keys."


def _workspace_in_scope(key_workspace, active_workspace) -> bool:
    # Must match tfc.utils.base_model.workspace_scope_q so rendered workspace
    # names stay aligned with the queryset visibility rule.
    if key_workspace is None or getattr(key_workspace, "deleted", False):
        return False
    if active_workspace is None:
        return True
    if key_workspace.id == active_workspace.id:
        return True
    return bool(
        getattr(active_workspace, "is_default", False)
        and getattr(key_workspace, "is_default", False)
        and key_workspace.organization_id == active_workspace.organization_id
    )


class ListApiKeysInput(PydanticBaseModel):
    key_type: Optional[str] = Field(
        default=None,
        description=(
            "Filter by key type: 'system', 'user', 'mcp', "
            "'coding_agent', or 'rl_trainer'"
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Max results to return")


@register_tool
class ListApiKeysTool(BaseTool):
    name = "list_api_keys"
    description = (
        "Lists API keys visible in the active workspace (plus organization "
        "coding-agent keys). Shows key prefix (masked), type, in-scope "
        "workspace, owner name, creation date, and status. "
        "Requires Owner or Admin permissions."
    )
    category = "users"
    input_model = ListApiKeysInput

    def execute(self, params: ListApiKeysInput, context: ToolContext) -> ToolResult:
        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        from django.db.models import Q

        from accounts.models.user import OrgApiKey
        from accounts.services.organization_access import is_organization_admin
        from tfc.constants.levels import Level
        from tfc.permissions.utils import is_read_only_user
        from tfc.utils.base_model import workspace_scope_q

        actor = context.user
        org = context.organization
        workspace = context.workspace

        if (
            org is None
            or actor is None
            or not getattr(actor, "is_authenticated", False)
        ):
            return ToolResult.permission_denied(_ACCESS_DENIED_MESSAGE)

        # Only Owner or Admin roles list API keys. Every refusal carries the
        # same message, so it does not say which check failed.
        if not is_organization_admin(actor, org):
            return ToolResult.permission_denied(_ACCESS_DENIED_MESSAGE)

        if workspace is not None:
            if (
                workspace.organization_id != org.id
                or workspace.deleted
                or not workspace.is_active
                or is_read_only_user(actor, workspace)
            ):
                return ToolResult.permission_denied(_ACCESS_DENIED_MESSAGE)
        else:
            org_level = actor.get_membership_level(org)
            if (
                org_level is None
                or org_level < Level.MEMBER
                or not actor.has_global_workspace_access(org)
            ):
                return ToolResult.permission_denied(_ACCESS_DENIED_MESSAGE)

        # Sandbox ingest keys and the platform's own emit keys belong to the
        # platform, so they are never listed, whatever ``key_type`` asks for.
        # Ordinary keys follow the active workspace's visibility rules, matching
        # REST, while coding-agent keys stay organization-wide so they remain
        # discoverable and revocable from any workspace.
        qs = OrgApiKey.no_workspace_objects.filter(organization=org).exclude(
            type__in=("ingest", "platform_emit")
        )

        if workspace is not None:
            qs = qs.filter(
                workspace_scope_q(OrgApiKey, workspace) | Q(type="coding_agent")
            )

        qs = qs.select_related("workspace", "user", "minted_by").order_by("-created_at")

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
            ws = key.workspace
            if ws is not None and _workspace_in_scope(ws, workspace):
                workspace_name = ws.name
            else:
                workspace_name = "—"
            owner = key.user or key.minted_by
            owner_name = getattr(owner, "name", None) or "—"

            rows.append(
                [
                    format_uuid(key.id),
                    key.name or "—",
                    key.type,
                    masked_key,
                    workspace_name,
                    owner_name,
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
                    "user": owner_name,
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
