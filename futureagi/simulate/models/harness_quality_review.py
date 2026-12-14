from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models.harness_named_suites import MAX_SCENARIO_KEY_LENGTH
from tfc.utils.base_model import BaseModel

MAX_BULK_QUALITY_REVIEW_KEYS = 50
MAX_QUALITY_REVIEW_NOTE_LENGTH = 500


class QualityReviewStatus(models.TextChoices):
    UNREVIEWED = "unreviewed", "Unreviewed"
    LOOKS_GOOD = "looks_good", "Looks good"
    FLAGGED = "flagged", "Flagged"
    SET_ASIDE = "set_aside", "Set aside"


class HarnessScenarioQualityReview(BaseModel):
    """Human spot-check judgment on one scenario of an environment."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="scenario_quality_reviews",
        db_index=False,
    )
    scenario_key = models.CharField(max_length=MAX_SCENARIO_KEY_LENGTH)
    status = models.CharField(
        max_length=16,
        choices=QualityReviewStatus.choices,
        default=QualityReviewStatus.UNREVIEWED,
        db_default=QualityReviewStatus.UNREVIEWED,
    )
    note = models.CharField(
        max_length=MAX_QUALITY_REVIEW_NOTE_LENGTH, blank=True, default="", db_default=""
    )
    reviewed_digest = models.CharField(
        max_length=71, blank=True, default="", db_default=""
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_harness_quality_review"
        constraints = [
            models.UniqueConstraint(
                fields=["environment", "scenario_key"],
                condition=Q(deleted=False),
                name="uniq_harness_quality_review_key",
            ),
        ]
        indexes = [
            models.Index(
                fields=["environment", "status"],
                name="idx_hquality_review_env_status",
            ),
        ]
