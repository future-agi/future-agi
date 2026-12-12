"""One classification setup per dataset, separate from editable metadata."""

from django.db import models


class DatasetClassification(models.Model):
    dataset = models.OneToOneField(
        "model_hub.Dataset",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="classification_configuration",
    )
    setup = models.JSONField(default=dict)
