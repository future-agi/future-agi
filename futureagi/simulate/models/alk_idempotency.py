"""Idempotency records for ALK simulate ingestion provision and start endpoints."""

from __future__ import annotations

import uuid

from django.db import models

from accounts.models import Organization


class ALKSimulateIdempotency(models.Model):
    """Durable per-org, per-endpoint idempotency record for SDK simulate ingestion."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="alk_simulate_idempotency_records",
        db_index=False,
    )
    endpoint = models.CharField(max_length=32)
    idempotency_key = models.CharField(max_length=255)
    request_fingerprint = models.CharField(max_length=64)
    response_payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "simulate_alk_idempotency"
        indexes = [
            models.Index(fields=["created_at"], name="idx_sim_alk_idemp_created_at"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "endpoint", "idempotency_key"],
                name="uq_sim_alk_idemp_org_ep_key",
            ),
        ]
