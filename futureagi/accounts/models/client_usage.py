import uuid

from django.db import models

from accounts.models.workspace import Workspace


class ClientUsage(models.Model):
    """Per-workspace record of allowlisted API-key clients observed in traffic."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="client_usages",
    )
    client_id = models.CharField(max_length=40)
    version = models.CharField(max_length=32, default="", blank=True)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "client_id", "version"],
                name="uniq_client_usage",
            )
        ]
        indexes = [
            models.Index(
                fields=["workspace", "-last_seen_at"],
                name="idx_client_usage_ws_last_seen",
            )
        ]

    def __str__(self) -> str:
        ver = f"/{self.version}" if self.version else ""
        return f"{self.workspace_id}:{self.client_id}{ver}"
