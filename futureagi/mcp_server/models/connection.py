import uuid

from django.db import models
from django.db.models import F
from django.utils import timezone

from mcp_server.constants import CONNECTION_MODE_CHOICES
from tfc.utils.base_model import BaseModel


class MCPConnection(BaseModel):
    """Represents a user's MCP configuration for a workspace."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="mcp_connections",
    )
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="mcp_connections",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="mcp_connections",
    )
    connection_mode = models.CharField(
        max_length=20,
        choices=CONNECTION_MODE_CHOICES,
        default="remote",
    )
    is_active = models.BooleanField(default=True)
    # The database default keeps inserts that do not name the column (a pod of
    # the previous release, while a deploy rolls) working.
    reconnect_required = models.BooleanField(default=False, db_default=False)
    oauth_token_encrypted = models.TextField(null=True, blank=True)
    oauth_refresh_token_encrypted = models.TextField(null=True, blank=True)
    oauth_token_expires_at = models.DateTimeField(null=True, blank=True)
    oauth_generation = models.PositiveIntegerField(default=0, db_default=0)
    oauth_disabled_at = models.DateTimeField(null=True, blank=True)
    api_key = models.ForeignKey(
        "accounts.OrgApiKey",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_connections",
    )
    client_name = models.CharField(max_length=100, blank=True, default="")
    client_version = models.CharField(max_length=50, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "workspace"],
                condition=models.Q(deleted=False),
                name="unique_mcp_connection_per_user_workspace",
            ),
        ]

    def save(self, *args, **kwargs):
        ending = not self.is_active or self.deleted
        adding = self._state.adding
        disabled_at = None
        if ending:
            disabled_at = timezone.now()
            self.oauth_token_encrypted = None
            self.oauth_token_expires_at = None
            self.oauth_refresh_token_encrypted = None
            self.oauth_disabled_at = disabled_at
            if adding:
                self.oauth_generation = int(self.oauth_generation or 0) + 1
            else:
                self.oauth_generation = F("oauth_generation") + 1
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                fields = set(update_fields)
                fields.update(
                    {
                        "oauth_token_encrypted",
                        "oauth_token_expires_at",
                        "oauth_refresh_token_encrypted",
                        "oauth_generation",
                        "oauth_disabled_at",
                    }
                )
                kwargs = {**kwargs, "update_fields": list(fields)}
        super().save(*args, **kwargs)
        if ending:
            if not adding:
                self.refresh_from_db(fields=["oauth_generation"])
            from mcp_server.oauth_revocation import sync_connection_revocation_cache
            from mcp_server.refresh_tokens import revoke_connection_refresh_families

            revoke_connection_refresh_families([self.pk], now=disabled_at)
            sync_connection_revocation_cache(
                self.pk,
                str(self.oauth_generation),
                disabled_at=disabled_at,
            )

    def __str__(self):
        return f"MCPConnection({self.user}, {self.workspace})"
