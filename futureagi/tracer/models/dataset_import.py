"""Durable Observe import identity, independent of optional row-source display."""

from django.db import models


class DatasetImportReceipt(models.Model):
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    project = models.ForeignKey("tracer.Project", on_delete=models.CASCADE)
    span_id = models.CharField(max_length=255)
    # Keep the receipt even if the imported row is subsequently removed.
    row_id = models.UUIDField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "project", "span_id"],
                name="unique_dataset_span_import",
            )
        ]


class DatasetImportChunkReceipt(models.Model):
    """The committed result and pending usage event for one Observe chunk."""

    operation_id = models.UUIDField()
    chunk_index = models.PositiveIntegerField()
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    event_id = models.UUIDField()
    rows_created = models.PositiveIntegerField()
    cells_created = models.PositiveIntegerField()
    data_size = models.BigIntegerField()
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["operation_id", "chunk_index"],
                name="unique_dataset_import_chunk",
            )
        ]
        indexes = [
            models.Index(
                fields=["created_at"],
                condition=models.Q(published_at__isnull=True),
                name="dataset_import_chunk_pending",
            )
        ]
