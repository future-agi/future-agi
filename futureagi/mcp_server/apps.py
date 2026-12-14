from typing import Any

from django.apps import AppConfig
from django.db.models.signals import pre_delete


def _invalidate_mcp_connections_for_deleted_api_key(
    sender: Any,
    instance: Any,
    **kwargs: Any,
) -> None:
    from mcp_server.oauth_revocation import invalidate_connections_for_api_key

    invalidate_connections_for_api_key(getattr(instance, "pk", None))


class McpServerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "mcp_server"
    verbose_name = "MCP Server"

    def ready(self) -> None:
        from accounts.models.user import OrgApiKey

        pre_delete.connect(
            _invalidate_mcp_connections_for_deleted_api_key,
            sender=OrgApiKey,
            dispatch_uid="mcp_server_invalidate_connections_for_deleted_api_key",
        )
