"""Dataset-owned, immutable stored-score comparison snapshots."""

import uuid

from django.db import models


class DatasetBestOfResult(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dataset = models.ForeignKey(
        "model_hub.Dataset", on_delete=models.CASCADE, related_name="best_of_results"
    )
    payload = models.JSONField(default=dict)
    # History never needs to load every snapshot's potentially large row matrix.
    summary = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "model_hub_dataset_best_of_result"
        indexes = [
            models.Index(
                fields=["dataset", "-created_at"],
                name="best_of_dataset_time",
            ),
        ]
