"""Review proposals, separate from live cells until an owner decides."""

import uuid

from django.conf import settings
from django.db import models


class DatasetCorrection(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    row = models.ForeignKey("model_hub.Row", on_delete=models.CASCADE)
    column = models.ForeignKey("model_hub.Column", on_delete=models.CASCADE)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    before = models.TextField(null=True)
    after = models.TextField(null=True)
    reason = models.TextField()
    source = models.JSONField(default=dict)
    status = models.CharField(
        max_length=12,
        default="suggested",
        choices=[
            ("suggested", "Suggested"),
            ("applied", "Applied"),
            ("dismissed", "Dismissed"),
        ],
    )
    applied_version = models.ForeignKey(
        "model_hub.DatasetVersion", on_delete=models.SET_NULL, null=True
    )
    applied_number = models.PositiveIntegerField(null=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="correction_decisions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["dataset", "status", "-created_at"],
                name="correction_dataset_status_idx",
            )
        ]
