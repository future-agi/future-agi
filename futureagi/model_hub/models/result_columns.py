"""Retained result definitions inherit ownership from their dataset."""

from django.db import models


class DatasetResultColumns(models.Model):
    dataset = models.OneToOneField(
        "model_hub.Dataset",
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="result_column_configuration",
    )
    columns = models.JSONField(default=list)
