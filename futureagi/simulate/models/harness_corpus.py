"""BYO corpus bucket source and license acknowledgement record.

Not CDC-mirrored. One row per BYO corpus ``HarnessSuiteRelease``, binding the customer's
bucket coordinates, encrypted secret reference, and verified license acknowledgement.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from accounts.models import Organization
from tfc.utils.base_model import BaseModel


class HarnessCorpusSource(BaseModel):
    """A customer's own bucket behind one corpus release, and who accepted its license."""

    class Provider(models.TextChoices):
        S3 = "s3", "Amazon S3"
        GCS = "gcs", "Google Cloud Storage"
        MINIO = "minio", "MinIO / S3-compatible"
        HF = "hf", "Hugging Face"
        PLATFORM = "platform", "Platform"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="harness_corpus_sources",
    )
    suite = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        on_delete=models.PROTECT,
        related_name="corpus_sources",
    )
    provider = models.CharField(max_length=16, choices=Provider.choices)
    endpoint = models.CharField(max_length=2048, blank=True, default="")
    region = models.CharField(max_length=64, blank=True, default="")
    bucket = models.CharField(max_length=255)
    prefix = models.CharField(max_length=1024, blank=True, default="")
    # Name of a HostedHarnessSecret holding encrypted bucket/read credentials; "" for public.
    secret_name = models.CharField(max_length=255, blank=True, default="")
    license_spdx = models.CharField(max_length=64)
    commercial_use = models.BooleanField(default=False, db_default=False)
    license_sha256 = models.CharField(max_length=64)
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_harness_corpus_source"
        constraints = [
            models.CheckConstraint(
                condition=Q(commercial_use=True) | Q(acknowledged_at__isnull=False),
                name="chk_corpus_source_license_ack",
            ),
            models.UniqueConstraint(
                fields=["suite"],
                condition=Q(deleted=False),
                name="uq_corpus_source_active_suite",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "deleted"],
                name="idx_corpus_source_org_del",
            ),
        ]
