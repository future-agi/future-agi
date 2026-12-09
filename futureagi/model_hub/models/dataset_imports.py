"""Durable reviewed batches and credential-free saved import configurations."""

import uuid

from django.conf import settings
from django.db import models


class DatasetImportSource(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    name = models.CharField(max_length=200)
    config = models.JSONField()
    window = models.CharField(max_length=8, default="7d")
    on_refresh = models.CharField(max_length=16, default="append")
    paused = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class DatasetImportJob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Empty only while a preview that creates a new dataset waits for its commit.
    dataset = models.ForeignKey(
        "model_hub.Dataset", null=True, on_delete=models.CASCADE
    )
    workspace = models.ForeignKey("accounts.Workspace", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    source = models.ForeignKey(
        DatasetImportSource, null=True, on_delete=models.SET_NULL
    )
    state = models.CharField(max_length=16, default="preview")
    config = models.JSONField()
    snapshot = models.JSONField(default=list)
    items = models.JSONField(default=list)
    idempotency_key = models.UUIDField(null=True)
    fingerprint = models.CharField(max_length=64, default="")
    total = models.PositiveIntegerField(default=0)
    done = models.PositiveIntegerField(default=0)
    result = models.JSONField(null=True)
    error = models.CharField(max_length=200, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "idempotency_key"],
                name="dataset_import_request_unique",
            )
        ]


class ImportImageSlotClaim(models.Model):
    """The per-slot claim and usage receipt for one imported image.

    One row per (dataset, row, column, slot), inserted if absent before any
    put. The holder of a live claim_token is the only attempt that may put,
    publish or write the cell. image_url and amount are recorded with the put
    and form the owed usage; published_at is the receipt for its event.
    cell_id is set in the same transaction that writes the cell.

    Every attempt stores its object under object_prefix plus its own claim
    token; stored_key is the one key recorded with the put, which the cell
    and the event reference. Any other key under the prefix is an
    uncommitted attempt's object, and every key under the prefix is the
    slot's tenant data.

    organization_id is the tenant of the slot's dataset, recorded when the
    claim is taken, so the claim stays tenant-scoped after the dataset is
    gone. lease_granted_until is the latest lease ever granted on the slot
    and is never cleared: no attempt can start a put after it.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Plain ids: a claim must not depend on the dataset row still existing.
    dataset_id = models.UUIDField()
    row_id = models.UUIDField()
    column_id = models.UUIDField()
    slot = models.PositiveSmallIntegerField(default=0)
    event_id = models.UUIDField()
    claim_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    object_prefix = models.TextField(null=True)
    stored_key = models.TextField(null=True)
    image_url = models.TextField(null=True)
    amount = models.BigIntegerField(null=True)
    published_at = models.DateTimeField(null=True)
    cell_id = models.UUIDField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    organization_id = models.UUIDField(null=True)
    lease_granted_until = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset_id", "row_id", "column_id", "slot"],
                name="import_image_slot_claim_unique",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization_id", "id"],
                name="import_image_slot_claim_org",
            )
        ]
