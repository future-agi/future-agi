"""Admin-editable and syncable pricing table for platform-managed MCP tools.

Each row defines the upstream cost per unit and optional basis-points adjustment
(0 = upstream pass-through) for either a connector default rate
(``tool_name=""``) or a per-tool override (e.g. ``app_id="parallel-task",
tool_name="deep_research"``).

Money math uses exact integer half-up arithmetic in micros (1 USD = 1_000_000
micros) so Django settlement and the Go gateway agree to the exact micro.
"""

from __future__ import annotations

import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import TypedDict

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

MICROS_PER_USD = 1_000_000
BPS_DENOM = 10_000
DEFAULT_MANAGED_TOOL_MARKUP_BPS = 0  # 0% upstream pass-through


class ToolPriceCardPayloadItem(TypedDict):
    app_id: str
    tool_name: str
    unit: str
    upstream_micros: int
    billed_micros: int
    markup_micros: int
    markup_bps: int
    free_on_failure: bool
    max_micros_per_call: int | None
    vendor_pricing_url: str
    last_verified_at: str | None
    price_effective_until: str | None


def usd_to_micros(usd: Decimal | int | float | str | None) -> int:
    """Convert a non-negative USD amount to integer micros (half-up)."""
    if usd is None:
        return 0
    dec = usd if isinstance(usd, Decimal) else Decimal(str(usd))
    if dec <= Decimal("0"):
        return 0
    return int(
        (dec * Decimal(MICROS_PER_USD)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def micros_to_usd(micros: int) -> Decimal:
    """Convert integer micros to a 6-decimal-place USD Decimal."""
    return (Decimal(int(micros)) / Decimal(MICROS_PER_USD)).quantize(
        Decimal("0.000001")
    )


def apply_markup_micros(upstream_micros: int, markup_bps: int) -> tuple[int, int]:
    """Return ``(billed_micros, adjustment_micros)`` using exact half-up integer math."""
    upstream = max(0, int(upstream_micros))
    bps = max(0, int(markup_bps))
    if upstream == 0:
        return 0, 0
    billed = (upstream * (BPS_DENOM + bps) + (BPS_DENOM // 2)) // BPS_DENOM
    delta = max(0, billed - upstream)
    return billed, delta


class ManagedToolPriceRate(models.Model):
    """Per-unit pricing rate for a platform-managed connector or specific tool."""

    class Unit(models.TextChoices):
        CALL = "call", "Call"
        SEARCH = "search", "Search"
        PAGE = "page", "Page"
        QUERY = "query", "Query"
        SESSION = "session", "Session"
        TASK = "task", "Task"
        CREDIT = "credit", "Credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    app_id = models.CharField(
        max_length=64,
        db_index=True,
        help_text="Canonical catalog app_id (e.g. exa, parallel-search, firecrawl).",
    )
    tool_name = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="Empty for connector default rate; set for per-tool override.",
    )
    unit = models.CharField(
        max_length=32,
        choices=Unit.choices,
        default=Unit.CALL,
    )
    upstream_usd_per_unit = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        validators=[MinValueValidator(Decimal("0.000000"))],
        help_text="Direct upstream vendor unit cost in USD (6 decimal places).",
    )
    markup_bps = models.IntegerField(
        default=DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        validators=[MinValueValidator(0), MaxValueValidator(50000)],
        help_text="Additional basis points (0 = upstream pass-through).",
    )
    free_on_failure = models.BooleanField(
        default=True,
        help_text="When True, failed upstream vendor calls charge $0 to the customer.",
    )
    max_usd_per_call = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.000000"))],
        help_text="Optional upstream USD ceiling per single tool invocation.",
    )
    vendor_pricing_url = models.URLField(
        max_length=512,
        blank=True,
        default="",
        help_text="Canonical vendor pricing documentation URL for verification.",
    )
    last_verified_at = models.DateTimeField(
        default=timezone.now,
        help_text="Timestamp when this vendor rate was last verified.",
    )
    price_effective_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Optional expiry timestamp after which sync/admin flags this rate as stale.",
    )
    is_active = models.BooleanField(default=True, db_index=True)
    is_custom_override = models.BooleanField(
        default=False,
        help_text="Preserved by sync_managed_tool_pricing unless --force is supplied.",
    )
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agentcc_managed_tool_price_rate"
        ordering = ["app_id", "tool_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["app_id", "tool_name"],
                name="agentcc_mtpr_app_tool_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(upstream_usd_per_unit__gte=Decimal("0")),
                name="agentcc_mtpr_upstream_gte_0",
            ),
            models.CheckConstraint(
                condition=models.Q(markup_bps__gte=0, markup_bps__lte=50000),
                name="agentcc_mtpr_markup_bps_range",
            ),
        ]
        indexes = [
            models.Index(
                fields=["app_id", "is_active"],
                name="agentcc_mtpr_app_active_idx",
            ),
        ]

    @property
    def upstream_micros_per_unit(self) -> int:
        return usd_to_micros(self.upstream_usd_per_unit)

    @property
    def billed_micros_per_unit(self) -> int:
        billed, _ = apply_markup_micros(self.upstream_micros_per_unit, self.markup_bps)
        return billed

    @property
    def markup_micros_per_unit(self) -> int:
        _, delta = apply_markup_micros(self.upstream_micros_per_unit, self.markup_bps)
        return delta

    @property
    def max_micros_per_call(self) -> int | None:
        if self.max_usd_per_call is None:
            return None
        return usd_to_micros(self.max_usd_per_call)

    @property
    def billed_usd_per_unit(self) -> Decimal:
        return micros_to_usd(self.billed_micros_per_unit)

    def to_price_card_payload(self) -> ToolPriceCardPayloadItem:
        """Serialize to the gateway tool-price-card-v1 JSON feed schema."""
        upstream_micros = self.upstream_micros_per_unit
        billed_micros, delta_micros = apply_markup_micros(
            upstream_micros, self.markup_bps
        )
        return {
            "app_id": self.app_id,
            "tool_name": self.tool_name,
            "unit": self.unit,
            "upstream_micros": upstream_micros,
            "billed_micros": billed_micros,
            "markup_micros": delta_micros,
            "markup_bps": int(self.markup_bps),
            "free_on_failure": bool(self.free_on_failure),
            "max_micros_per_call": self.max_micros_per_call,
            "vendor_pricing_url": self.vendor_pricing_url,
            "last_verified_at": (
                self.last_verified_at.isoformat() if self.last_verified_at else None
            ),
            "price_effective_until": (
                self.price_effective_until.isoformat()
                if self.price_effective_until
                else None
            ),
        }

    def __str__(self) -> str:
        target = f"{self.app_id}/{self.tool_name}" if self.tool_name else self.app_id
        return f"{target} (${self.upstream_usd_per_unit}/{self.unit}, +{self.markup_bps}bps)"
