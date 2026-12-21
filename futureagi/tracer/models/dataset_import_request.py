"""Durable admission for a client-keyed Observe span import."""

import uuid

from django.conf import settings
from django.db import models


class DatasetImportRequest(models.Model):
    class Kind(models.TextChoices):
        NEW = "new"
        EXISTING = "existing"

    # Also the operation ID sent with each chunk.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE)
    workspace = models.ForeignKey(
        "accounts.Workspace", on_delete=models.SET_NULL, null=True
    )
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    idempotency_key = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    span_ids = models.JSONField()
    chunk_size = models.PositiveIntegerField()
    # Freeze inferred project scope and column IDs as well as the span selection.
    project_id = models.UUIDField()
    column_mapping = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("organization", "user", "idempotency_key"),
                name="unique_dataset_import_request_key",
            )
        ]
