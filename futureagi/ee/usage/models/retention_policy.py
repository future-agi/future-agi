"""Variable Data Retention Policy & Gateway Log Storage persistence.

Supports per-organization, per-data-type retention windows (Traces & spans,
Gateway logs, Eval results, Simulation recordings) with:
- Tier-included floors (Developer 14d, Team 30d, Business 90d, Enterprise 365d)
- Transparent incremental GB-month / per-day overage rating
- 7-day grace period when shortening an active retention window
- Gateway log storage mode selection (Off $0, Raw $0.50/GB, Full Observe $1.00/GB)
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from accounts.models.organization import Organization
from accounts.models.user import User
from tfc.utils.base_model import BaseModel


class RetentionDataTypeChoices(models.TextChoices):
    TRACES = "traces", "Traces & spans"
    GATEWAY_LOGS = "gateway_logs", "Gateway logs"
    EVAL_RESULTS = "eval_results", "Eval results"
    SIMULATION_RECORDINGS = "simulation_recordings", "Simulation recordings"


class GatewayLogStorageModeChoices(models.TextChoices):
    OFF = "off", "Off (ZDR passthrough · $0)"
    RAW_050 = "raw_050", "Raw gateway logs ($0.50/GB)"
    OBSERVE_100 = "observe_100", "Full Observe traces ($1.00/GB)"


RETENTION_DATA_TYPE_ALIASES: dict[str, str] = {
    "traces": RetentionDataTypeChoices.TRACES,
    "trace": RetentionDataTypeChoices.TRACES,
    "spans": RetentionDataTypeChoices.TRACES,
    "gateway_logs": RetentionDataTypeChoices.GATEWAY_LOGS,
    "gateway_log": RetentionDataTypeChoices.GATEWAY_LOGS,
    "logs": RetentionDataTypeChoices.GATEWAY_LOGS,
    "eval_results": RetentionDataTypeChoices.EVAL_RESULTS,
    "evals": RetentionDataTypeChoices.EVAL_RESULTS,
    "simulation_recordings": RetentionDataTypeChoices.SIMULATION_RECORDINGS,
    "sim_recordings": RetentionDataTypeChoices.SIMULATION_RECORDINGS,
    "simulations": RetentionDataTypeChoices.SIMULATION_RECORDINGS,
}

GATEWAY_LOG_STORAGE_MODE_ALIASES: dict[str, str] = {
    "off": GatewayLogStorageModeChoices.OFF,
    "zdr": GatewayLogStorageModeChoices.OFF,
    "on": GatewayLogStorageModeChoices.RAW_050,
    "store": GatewayLogStorageModeChoices.RAW_050,
    "default": GatewayLogStorageModeChoices.RAW_050,
    "raw": GatewayLogStorageModeChoices.RAW_050,
    "raw_050": GatewayLogStorageModeChoices.RAW_050,
    "indexed": GatewayLogStorageModeChoices.OBSERVE_100,
    "full": GatewayLogStorageModeChoices.OBSERVE_100,
    "observe": GatewayLogStorageModeChoices.OBSERVE_100,
    "observe_100": GatewayLogStorageModeChoices.OBSERVE_100,
}

CANONICAL_RETENTION_DATA_TYPES: tuple[str, ...] = (
    RetentionDataTypeChoices.TRACES,
    RetentionDataTypeChoices.GATEWAY_LOGS,
    RetentionDataTypeChoices.EVAL_RESULTS,
    RetentionDataTypeChoices.SIMULATION_RECORDINGS,
)


def normalize_retention_data_type(value: str | None) -> str | None:
    """Normalize data type aliases (e.g. 'sim_recordings' -> 'simulation_recordings')."""
    if value is None:
        return None
    key = str(value).strip().lower()
    return RETENTION_DATA_TYPE_ALIASES.get(key)


def normalize_gateway_log_storage_mode(value: str | None) -> str | None:
    """Normalize gateway log storage mode aliases to canonical DB choices."""
    if value is None:
        return None
    key = str(value).strip().lower()
    return GATEWAY_LOG_STORAGE_MODE_ALIASES.get(key)


class OrganizationRetentionPolicy(BaseModel):
    """Per-organization, per-data-type retention window and gateway log storage policy."""

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="retention_policies",
        db_index=True,
    )
    data_type = models.CharField(
        max_length=32,
        choices=RetentionDataTypeChoices.choices,
        db_index=True,
    )
    retention_days = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(3650)],
        help_text="Active retention window in days (1–3650).",
    )
    gateway_log_storage_mode = models.CharField(
        max_length=24,
        choices=GatewayLogStorageModeChoices.choices,
        default=GatewayLogStorageModeChoices.RAW_050,
        help_text="Gateway log payload persistence mode (only applies to gateway_logs).",
    )
    pending_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(3650)],
        help_text="Scheduled shorter retention window pending 7-day deletion grace period.",
    )
    pending_effective_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="UTC timestamp when a scheduled shortening takes effect.",
    )
    custom_enterprise_override = models.BooleanField(
        default=False,
        help_text="True when retention_days uses a custom Enterprise contract window outside standard presets.",
    )
    set_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    days_saved_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=(
            "When somebody last saved the days. Empty: before the nightly jobs of Cloud "
            "went by them. Such days are not in force there until they are saved again."
        ),
    )

    class Meta:
        db_table = "usage_organization_retention_policy"
        indexes = [
            models.Index(
                fields=["organization", "data_type"],
                name="idx_org_ret_policy_org_type",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "data_type"],
                condition=Q(deleted=False),
                name="uniq_active_org_retention_policy_per_data_type",
            ),
        ]

    def clean(self):
        super().clean()
        from ee.usage.services.retention_policy import (
            _retention_deletion_worker_available,
        )

        if not _retention_deletion_worker_available():
            if self.pk:
                prev = (
                    OrganizationRetentionPolicy.objects.filter(pk=self.pk)
                    .values("retention_days", "pending_days")
                    .first()
                )
                if prev and (
                    prev["retention_days"] != self.retention_days
                    or prev["pending_days"] != self.pending_days
                ):
                    raise ValidationError(
                        "Retention day windows cannot be modified when the deletion worker is unavailable."
                    )
            else:
                raise ValidationError(
                    "Retention policies cannot be created when the deletion worker is unavailable."
                )
        if self.pending_days is not None and self.pending_days >= self.retention_days:
            raise ValidationError(
                {
                    "pending_days": "Pending shortening days must be strictly less than active retention_days."
                }
            )
        if self.pending_days is not None and self.pending_effective_at is None:
            raise ValidationError(
                {
                    "pending_effective_at": "pending_effective_at is required when pending_days is set."
                }
            )

    def __str__(self) -> str:
        return f"Org {self.organization_id} · {self.data_type}: {self.retention_days}d"
