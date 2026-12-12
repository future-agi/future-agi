"""Live, admin-editable & syncable pricing table for platform-managed MCP tools.

Each row defines the upstream cost per unit and Future AGI markup in basis
points for either a connector's default rate (``tool_name=""``) or a specific
tool override (e.g. ``app_id="parallel-task", tool_name="deep_research"``).

Money math uses exact integer half-up arithmetic in micros (1 USD = 1_000_000
micros) so Django settlement and the Go gateway agree to the exact micro.
"""

from __future__ import annotations

import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

MICROS_PER_USD = 1_000_000
BPS_DENOM = 10_000
DEFAULT_MANAGED_TOOL_MARKUP_BPS = 0  # 0.00% upstream pass-through (Pricing V2)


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
    """Return ``(billed_micros, markup_micros)`` using exact half-up integer math."""
    upstream = max(0, int(upstream_micros))
    bps = max(0, int(markup_bps))
    if upstream == 0:
        return 0, 0
    billed = (upstream * (BPS_DENOM + bps) + (BPS_DENOM // 2)) // BPS_DENOM
    markup = max(0, billed - upstream)
    return billed, markup


class ManagedToolPriceRate(models.Model):
    """Live per-unit pricing rate for a platform-managed connector or specific tool."""

    class Unit(models.TextChoices):
        CALL = "call", "Call"
        SEARCH = "search", "Search"
        PAGE = "page", "Page"
        QUERY = "query", "Query"
        SESSION = "session", "Session"
        TASK = "task", "Task"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    app_id = models.CharField(
        max_length=64,
        db_index=True,
        help_text="Canonical catalog app_id (e.g. 'exa', 'parallel-search', 'firecrawl').",
    )
    tool_name = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="Empty for connector default rate; set for per-tool override (e.g. 'deep_research').",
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
        help_text="Platform markup in basis points (0 = upstream pass-through).",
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
        verbose_name = "Managed Tool Price Rate"
        verbose_name_plural = "Managed Tool Price Rates"
        constraints = [
            models.UniqueConstraint(
                fields=["app_id", "tool_name"],
                name="agentcc_managed_tool_price_rate_app_tool_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(upstream_usd_per_unit__gte=Decimal("0.000000")),
                name="agentcc_mtpr_upstream_gte_0",
            ),
            models.CheckConstraint(
                condition=models.Q(markup_bps__gte=0, markup_bps__lte=50000),
                name="agentcc_mtpr_markup_bps_range",
            ),
        ]

    def __str__(self) -> str:
        target = f"{self.app_id}:{self.tool_name}" if self.tool_name else self.app_id
        return f"{target} (${self.billed_usd_per_unit}/{self.unit})"

    def save(self, *args, **kwargs):
        self.app_id = str(self.app_id or "").strip().lower()
        self.tool_name = str(self.tool_name or "").strip()
        super().save(*args, **kwargs)

    @property
    def upstream_micros_per_unit(self) -> int:
        return usd_to_micros(self.upstream_usd_per_unit)

    @property
    def billed_micros_per_unit(self) -> int:
        billed, _ = apply_markup_micros(self.upstream_micros_per_unit, self.markup_bps)
        return billed

    @property
    def markup_micros_per_unit(self) -> int:
        _, markup = apply_markup_micros(self.upstream_micros_per_unit, self.markup_bps)
        return markup

    @property
    def billed_usd_per_unit(self) -> Decimal:
        return micros_to_usd(self.billed_micros_per_unit)

    def is_stale(self, now=None) -> bool:
        if self.price_effective_until is None:
            return False
        return (now or timezone.now()) > self.price_effective_until

    def compute_call_costs(self, units: Decimal | int | float = 1) -> dict[str, int]:
        """Compute exact integer micro costs for ``units`` invocations."""
        unit_dec = units if isinstance(units, Decimal) else Decimal(str(units))
        if unit_dec <= Decimal("0"):
            unit_dec = Decimal("1")
        upstream_usd = self.upstream_usd_per_unit * unit_dec
        if self.max_usd_per_call is not None and upstream_usd > self.max_usd_per_call:
            upstream_usd = self.max_usd_per_call
        upstream_micros = usd_to_micros(upstream_usd)
        billed_micros, markup_micros = apply_markup_micros(
            upstream_micros, self.markup_bps
        )
        return {
            "upstream_cost_micros": upstream_micros,
            "billed_cost_micros": billed_micros,
            "markup_micros": markup_micros,
            "markup_bps": int(self.markup_bps),
        }
