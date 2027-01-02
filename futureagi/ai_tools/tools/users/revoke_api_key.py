from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool

if TYPE_CHECKING:
    from accounts.models.user import OrgApiKey

_KEY_NOT_FOUND_CONTENT = "**Not Found:** API key was not found."
_KEY_UNAVAILABLE_MESSAGE = (
    "API key not found or you do not have permission to revoke it."
)


class RevokeApiKeyInput(PydanticBaseModel):
    key_id: UUID = Field(description="UUID of the API key to revoke")


@register_tool
class RevokeApiKeyTool(BaseTool):
    name = "revoke_api_key"
    description = (
        "Permanently revokes (deletes) an API key so it can no longer be used for "
        "authentication. A revoked key cannot be re-enabled and no longer appears "
        "in list_api_keys; do not use this to disable a key temporarily. "
        "Requires Owner or Admin permissions, or being the key's creator."
    )
    category = "users"
    input_model = RevokeApiKeyInput

    def refusal_before_run(
        self, raw_params: dict | None, context: ToolContext
    ) -> ToolResult | None:
        params = self._validated(raw_params)
        if isinstance(params, ToolResult):
            return params
        assert isinstance(params, RevokeApiKeyInput)  # it is the input_model
        found = self._key_to_revoke(params, context)
        return found if isinstance(found, ToolResult) else None

    @staticmethod
    def _key_to_revoke(
        params: RevokeApiKeyInput, context: ToolContext
    ) -> tuple[OrgApiKey, ToolResult] | ToolResult:
        """The key and the answer for one that is not there, or why it stays."""
        from accounts.models.user import OrgApiKey
        from accounts.services.organization_access import (
            can_switch_key,
            is_organization_admin,
        )
        from ai_tools.tools.users._membership import refuse_support_session

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        actor = context.user
        if (
            org is None
            or actor is None
            or not getattr(actor, "is_authenticated", False)
        ):
            return ToolResult.permission_denied(_KEY_UNAVAILABLE_MESSAGE)

        is_admin = is_organization_admin(actor, org)
        if is_admin:
            unavailable = ToolResult(
                content=_KEY_NOT_FOUND_CONTENT,
                is_error=True,
                error_code="NOT_FOUND",
            )
        else:
            unavailable = ToolResult.permission_denied(_KEY_UNAVAILABLE_MESSAGE)

        try:
            api_key = OrgApiKey.no_workspace_objects.exclude(type="platform_emit").get(
                id=params.key_id, organization=org
            )
        except OrgApiKey.DoesNotExist:
            return unavailable

        if not can_switch_key(actor, api_key, is_admin):
            return unavailable
        return api_key, unavailable

    def execute(self, params: RevokeApiKeyInput, context: ToolContext) -> ToolResult:
        from accounts.models.user import OrgApiKey

        found = self._key_to_revoke(params, context)
        if isinstance(found, ToolResult):
            return found
        api_key, unavailable = found
        actor = context.user

        # A REST delete may commit after the lookup above. Re-read the row under
        # a lock and write only what revoking changes, so a deletion stays.
        with transaction.atomic():
            current = (
                OrgApiKey.no_workspace_objects.select_for_update()
                .filter(pk=api_key.pk)
                .first()
            )
            if current is None:
                return unavailable
            api_key = current

            if not api_key.enabled:
                return ToolResult.error(
                    f"API key '{api_key.name}' is already revoked/disabled.",
                    error_code="VALIDATION_ERROR",
                )

            from accounts.key_cache import publish_key_revocation

            api_key.enabled = False
            api_key.deleted = True
            api_key.deleted_at = timezone.now()
            api_key.save(
                update_fields=[
                    "enabled",
                    "deleted",
                    "deleted_at",
                    "updated_at",
                ]
            )
            transaction.on_commit(
                partial(publish_key_revocation, api_key.api_key, api_key.secret_key)
            )

        # Mask the key for display
        masked_key = f"{api_key.api_key[:8]}..." if api_key.api_key else "—"

        info = key_value_block(
            [
                ("Key ID", f"`{api_key.id}`"),
                ("Name", api_key.name),
                ("Type", api_key.type),
                ("Key Prefix", masked_key),
                ("Status", "Revoked (permanent, cannot be re-enabled)"),
                ("Revoked By", f"{actor.name} ({actor.email})"),
            ]
        )
        content = section("API Key Revoked", info)

        return ToolResult(
            content=content,
            data={
                "key_id": str(api_key.id),
                "name": api_key.name,
                "type": api_key.type,
                "enabled": False,
            },
        )
