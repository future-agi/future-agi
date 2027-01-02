"""Dataset-local ordered definitions; values always come from run evidence."""

from django.db import models


class DatasetDerivedMetrics(models.Model):
    dataset = models.OneToOneField(
        "model_hub.Dataset",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="derived_metric_definitions",
    )
    metrics = models.JSONField(default=list)
