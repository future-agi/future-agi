"""Row threads with immutable scope and a versioned comment payload."""

import uuid

from django.db import models


class DatasetRowComment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    row = models.ForeignKey(
        "model_hub.Row",
        on_delete=models.SET_NULL,
        null=True,
        related_name="collab_comments",
    )
    example = models.ForeignKey(
        "model_hub.DatasetVersionItem",
        on_delete=models.CASCADE,
        null=True,
        related_name="collab_comments",
    )
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, related_name="replies"
    )
    run_id = models.UUIDField(null=True)
    # Author/resolver names are snapshots, retained if an account is removed.
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["row", "run_id"], name="row_comment_run_idx")]
