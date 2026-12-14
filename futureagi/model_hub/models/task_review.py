"""Row-scoped review state; writes serialize on the parent dataset lock."""

from django.db import models


class TaskReview(models.Model):
    id = models.BigAutoField(primary_key=True)
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    row_id = models.UUIDField()
    state = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "row_id"],
                name="task_review_dataset_row",
            ),
        ]
