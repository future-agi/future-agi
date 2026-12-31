"""Upstream RL ecosystem pin tracking model for Env Hub (Track E)."""

from __future__ import annotations

import uuid

from django.db import models
from django.db.models import Q

from tfc.utils.base_model import BaseModel


class UpstreamEcosystem(models.TextChoices):
    HARBOR = "harbor", "Harbor (HF Hub)"
    MIMO = "mimo", "MiMo"
    NEMO_GYM = "nemo_gym", "NeMo Gym"
    VERIFIERS = "verifiers", "Verifiers"
    SKYRL_VERL = "skyrl_verl", "SkyRL / verl"


class UpstreamSourceKind(models.TextChoices):
    HF_DATASET = "hf_dataset", "Hugging Face Dataset"
    HF_SPACE = "hf_space", "Hugging Face Space"
    GITHUB = "github", "GitHub Repository"


class UpstreamStorageTier(models.IntegerChoices):
    FEATURED = 1, "Tier 1 (Featured / Warm)"
    LONG_TAIL = 2, "Tier 2 (Long-tail / Pull-through)"
    BYO = 3, "Tier 3 (Restricted / BYO Pointer)"


class UpstreamPinState(models.TextChoices):
    DISCOVERED = "discovered", "Discovered"
    POINTER = "pointer", "Pointer"
    MATERIALIZING = "materializing", "Materializing"
    CERTIFYING = "certifying", "Certifying"
    SEALED = "sealed", "Sealed"
    FAILED = "failed", "Failed"
    REFUSED = "refused", "Refused"
    TOMBSTONED = "tombstoned", "Tombstoned"


class UpstreamPinHealth(models.TextChoices):
    UNKNOWN = "unknown", "Unknown"
    HEALTHY = "healthy", "Healthy"
    MOVED = "moved", "Moved"
    GONE = "gone", "Gone"
    RELICENSED = "relicensed", "Relicensed"


class EnvHubUpstreamPin(BaseModel):
    Ecosystem = UpstreamEcosystem
    SourceKind = UpstreamSourceKind
    StorageTier = UpstreamStorageTier
    State = UpstreamPinState
    Health = UpstreamPinHealth

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ecosystem = models.CharField(max_length=24, choices=UpstreamEcosystem.choices)
    source_kind = models.CharField(max_length=24, choices=UpstreamSourceKind.choices)
    repo = models.CharField(max_length=200)
    subpath = models.CharField(max_length=256, blank=True, default="")
    revision = models.CharField(max_length=40)
    oci_digests = models.JSONField(default=dict, blank=True)

    tier = models.SmallIntegerField(choices=UpstreamStorageTier.choices)
    state = models.CharField(
        max_length=24,
        choices=UpstreamPinState.choices,
        default=UpstreamPinState.DISCOVERED,
    )
    health = models.CharField(
        max_length=24,
        choices=UpstreamPinHealth.choices,
        default=UpstreamPinHealth.UNKNOWN,
    )
    upstream_license_spdx = models.CharField(max_length=64, blank=True, default="")
    featured = models.BooleanField(default=False)

    pointer_version = models.ForeignKey(
        "simulate.EnvHubVersion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    certifying_version = models.ForeignKey(
        "simulate.EnvHubVersion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    sealed_version = models.ForeignKey(
        "simulate.EnvHubVersion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    prepare_started_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    last_error_message = models.CharField(max_length=500, blank=True, default="")
    tombstoned_at = models.DateTimeField(null=True, blank=True)
    tombstone_reason = models.CharField(max_length=280, blank=True, default="")
    materialize_attempts = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "simulate_env_hub_upstream_pin"
        constraints = [
            models.UniqueConstraint(
                fields=["ecosystem", "repo", "subpath", "revision"],
                condition=Q(deleted=False),
                name="uniq_envhub_upstream_pin",
            ),
            models.CheckConstraint(
                name="envhub_upstream_pin_sha40",
                condition=Q(revision__regex=r"^[0-9a-f]{40}$"),
            ),
            models.CheckConstraint(
                name="envhub_upstream_pin_tier3_no_sealed",
                condition=~Q(
                    tier=UpstreamStorageTier.BYO.value,
                    sealed_version__isnull=False,
                ),
            ),
            models.CheckConstraint(
                name="envhub_upstream_pin_tier3_no_certifying",
                condition=~Q(
                    tier=UpstreamStorageTier.BYO.value,
                    certifying_version__isnull=False,
                ),
            ),
            models.CheckConstraint(
                name="envhub_upstream_pin_tier_range",
                condition=Q(
                    tier__in=[
                        UpstreamStorageTier.FEATURED.value,
                        UpstreamStorageTier.LONG_TAIL.value,
                        UpstreamStorageTier.BYO.value,
                    ]
                ),
            ),
        ]
        indexes = [
            models.Index(
                fields=["health", "last_checked_at"],
                name="idx_envhub_upin_health_chk",
            ),
            models.Index(
                fields=["tier", "last_used_at"],
                name="idx_envhub_upin_tier_used",
            ),
        ]

    def __str__(self) -> str:
        suffix = f"#{self.subpath}" if self.subpath else ""
        return f"{self.ecosystem}:{self.repo}@{self.revision[:8]}{suffix}"
