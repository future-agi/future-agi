"""Verified managed-tool price catalog & sync service (OME-1596).

Provides:
- Canonical 26-vendor price table with 0% default markup, last_verified_at, and
  source_url for every vendor (sec-edgar, arxiv-papers-mcp, noaa-weather-mcp at $0).
- Feed payload for `/agentcc/internal/mcp/tool-price-cards/` polled by agentcc-gateway.
- Scheduled price-sync runner executed by Temporal schedule
  `agentcc-managed-tool-pricing-sync`.
- Micro-exact rating helper matching Go gateway `RateMCPCallExecution`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, TypedDict

import structlog
from django.db import transaction
from django.utils import timezone

from agentcc.models.managed_tool_price_rate import (
    ManagedToolPriceRate,
    apply_markup_micros,
)

logger = structlog.get_logger(__name__)

BYO_EXECUTION_FEE_MICROS = 240
MANAGED_EXECUTION_FEE_MICROS = 1500
DEFAULT_MANAGED_TOOL_MARKUP_BPS = 0
LAST_VERIFIED_DATE = "2026-12-13"


@dataclass(frozen=True)
class ManagedToolPriceCard:
    app_id: str
    unit: str
    upstream_usd_per_unit: str
    markup_bps: int
    last_verified_at: str
    source_url: str
    free_on_failure: bool = True

    @property
    def upstream_micros_per_unit(self) -> int:
        return int(
            (Decimal(self.upstream_usd_per_unit) * Decimal("1000000")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )

    @property
    def billed_micros_per_unit(self) -> int:
        markup = max(0, int(self.markup_bps))
        base = Decimal(self.upstream_micros_per_unit)
        added = (base * Decimal(markup) / Decimal("10000")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
        return int(base + added)

    def compute_call_costs(self, units: int | float | Decimal = 1) -> dict[str, int]:
        qty = max(Decimal("0"), Decimal(str(units)))
        upstream = int(
            (Decimal(self.upstream_micros_per_unit) * qty).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        billed = int(
            (Decimal(self.billed_micros_per_unit) * qty).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        return {
            "upstream_cost_micros": upstream,
            "billed_cost_micros": billed,
            "markup_micros": max(0, billed - upstream),
            "markup_bps": int(self.markup_bps),
        }

    def to_gateway_dict(self) -> dict[str, Any]:
        usd = float(Decimal(self.upstream_usd_per_unit))
        return {
            **asdict(self),
            "usd_per_unit": usd,
            "upstream_usd_per_unit": usd,
            "vendor_pricing_url": self.source_url,
            "upstream_micros_per_unit": self.upstream_micros_per_unit,
            "billed_micros_per_unit": self.billed_micros_per_unit,
        }


VERIFIED_MANAGED_TOOL_CARDS: tuple[ManagedToolPriceCard, ...] = (
    ManagedToolPriceCard(
        "parallel-search",
        "search",
        "0.005",
        0,
        "2026-12-11",
        "https://docs.parallel.ai/pricing",
    ),
    ManagedToolPriceCard(
        "parallel-task",
        "task",
        "0.025",
        0,
        "2026-12-11",
        "https://docs.parallel.ai/pricing",
    ),
    ManagedToolPriceCard(
        "exa", "search", "0.004", 0, "2026-12-14", "https://exa.ai/pricing"
    ),
    ManagedToolPriceCard(
        "firecrawl",
        "page",
        "0.001",
        0,
        "2026-12-12",
        "https://www.firecrawl.dev/pricing",
    ),
    ManagedToolPriceCard(
        "perplexity",
        "query",
        "0.005",
        0,
        "2026-12-12",
        "https://docs.perplexity.ai/guides/pricing",
    ),
    ManagedToolPriceCard(
        "tavily",
        "search",
        "0.008",
        0,
        "2026-12-14",
        "https://tavily.com/#pricing",
    ),
    ManagedToolPriceCard(
        "brave-search",
        "search",
        "0.005",
        0,
        "2026-12-12",
        "https://brave.com/search/api/",
    ),
    ManagedToolPriceCard(
        "jina-ai",
        "page",
        "0.001",
        0,
        "2026-12-14",
        "https://jina.ai/reader/#pricing",
    ),
    ManagedToolPriceCard(
        "serper", "search", "0.001", 0, "2026-12-12", "https://serper.dev/"
    ),
    ManagedToolPriceCard(
        "serpapi",
        "search",
        "0.015",
        0,
        "2026-12-14",
        "https://serpapi.com/pricing",
    ),
    ManagedToolPriceCard(
        "apify", "call", "0.010", 0, "2026-12-14", "https://apify.com/pricing"
    ),
    ManagedToolPriceCard(
        "browserbase",
        "session",
        "0.020",
        0,
        "2026-12-14",
        "https://www.browserbase.com/pricing",
    ),
    ManagedToolPriceCard(
        "scrapegraphai",
        "page",
        "0.010",
        0,
        "2026-12-12",
        "https://scrapegraphai.com/pricing",
    ),
    ManagedToolPriceCard(
        "spider-cloud",
        "page",
        "0.0005",
        0,
        "2026-12-12",
        "https://spider.cloud/pricing",
    ),
    ManagedToolPriceCard(
        "wolfram-alpha",
        "query",
        "0.005",
        0,
        "2026-12-11",
        "https://products.wolframalpha.com/api/pricing",
    ),
    ManagedToolPriceCard(
        "openweather",
        "call",
        "0.0015",
        0,
        "2026-12-11",
        "https://openweathermap.org/price",
    ),
    ManagedToolPriceCard(
        "sec-edgar",
        "query",
        "0",
        0,
        "2026-12-13",
        "https://www.sec.gov/edgar/sec-api-documentation",
    ),
    ManagedToolPriceCard(
        "kagi",
        "search",
        "0.025",
        0,
        "2026-12-14",
        "https://help.kagi.com/kagi/api/search.html",
    ),
    ManagedToolPriceCard(
        "you-com",
        "search",
        "0.005",
        0,
        "2026-12-14",
        "https://documentation.you.com/api-reference/pricing",
    ),
    ManagedToolPriceCard(
        "diffbot",
        "credit",
        "0.001",
        0,
        "2026-12-14",
        "https://www.diffbot.com/pricing/",
    ),
    ManagedToolPriceCard(
        "scrapingbee",
        "page",
        "0.002",
        0,
        "2026-12-12",
        "https://www.scrapingbee.com/pricing/",
    ),
    ManagedToolPriceCard(
        "zenrows",
        "page",
        "0.002",
        0,
        "2026-12-12",
        "https://www.zenrows.com/pricing",
    ),
    ManagedToolPriceCard(
        "linkup",
        "search",
        "0.005",
        0,
        "2026-12-14",
        "https://www.linkup.so/pricing",
    ),
    ManagedToolPriceCard(
        "valyu",
        "search",
        "0.006",
        0,
        "2026-12-12",
        "https://www.valyu.network/pricing",
    ),
    ManagedToolPriceCard(
        "arxiv-papers-mcp",
        "query",
        "0",
        0,
        "2026-12-13",
        "https://info.arxiv.org/help/api/index.html",
    ),
    ManagedToolPriceCard(
        "noaa-weather-mcp",
        "query",
        "0",
        0,
        "2026-12-13",
        "https://www.weather.gov/documentation/services-web-api",
    ),
    ManagedToolPriceCard(
        "cartesia",
        "call",
        "0.005",
        0,
        "2026-12-30",
        "https://cartesia.ai/pricing",
    ),
    ManagedToolPriceCard(
        "deepgram",
        "call",
        "0.0043",
        0,
        "2026-12-30",
        "https://deepgram.com/pricing",
    ),
    ManagedToolPriceCard(
        "elevenlabs",
        "call",
        "0.010",
        0,
        "2026-12-30",
        "https://elevenlabs.io/pricing",
    ),
    ManagedToolPriceCard(
        "google-gemini",
        "call",
        "0.002",
        0,
        "2026-12-30",
        "https://ai.google.dev/gemini-api/docs/pricing",
    ),
    ManagedToolPriceCard(
        "google-maps",
        "call",
        "0.005",
        0,
        "2026-12-30",
        "https://mapsplatform.google.com/pricing/",
    ),
    ManagedToolPriceCard(
        "mistral-ai",
        "call",
        "0.002",
        0,
        "2026-12-30",
        "https://mistral.ai/pricing",
    ),
    ManagedToolPriceCard(
        "agentmail",
        "call",
        "0.001",
        0,
        "2026-12-30",
        "https://agentmail.to/pricing",
    ),
    ManagedToolPriceCard(
        "fal-ai",
        "call",
        "0.010",
        0,
        "2026-12-30",
        "https://fal.ai/pricing",
    ),
    ManagedToolPriceCard(
        "browser-use",
        "session",
        "0.010",
        0,
        "2026-12-30",
        "https://browser-use.com/pricing",
    ),
    ManagedToolPriceCard(
        "cohere",
        "call",
        "0.002",
        0,
        "2026-12-30",
        "https://cohere.com/pricing",
    ),
    ManagedToolPriceCard(
        "openai",
        "call",
        "0.005",
        0,
        "2026-12-30",
        "https://openai.com/api/pricing/",
    ),
    ManagedToolPriceCard(
        "openrouter",
        "call",
        "0.005",
        0,
        "2026-12-30",
        "https://openrouter.ai/pricing",
    ),
    ManagedToolPriceCard(
        "vapi",
        "call",
        "0.005",
        0,
        "2026-12-30",
        "https://vapi.ai/pricing",
    ),
    ManagedToolPriceCard(
        "hugging-face",
        "call",
        "0.001",
        0,
        "2026-12-30",
        "https://huggingface.co/pricing",
    ),
    ManagedToolPriceCard(
        "hyperbrowser",
        "session",
        "0.010",
        0,
        "2026-12-30",
        "https://www.hyperbrowser.ai/pricing",
    ),
    ManagedToolPriceCard(
        "bright-data",
        "page",
        "0.002",
        0,
        "2026-12-30",
        "https://brightdata.com/pricing",
    ),
    ManagedToolPriceCard(
        "alpha-vantage",
        "call",
        "0.001",
        0,
        "2026-12-30",
        "https://www.alphavantage.co/premium/",
    ),
    ManagedToolPriceCard(
        "twelve-data",
        "call",
        "0.001",
        0,
        "2026-12-30",
        "https://twelvedata.com/pricing",
    ),
    ManagedToolPriceCard(
        "finnhub",
        "call",
        "0.001",
        0,
        "2026-12-30",
        "https://finnhub.io/pricing",
    ),
    ManagedToolPriceCard(
        "hunter",
        "call",
        "0.010",
        0,
        "2026-12-30",
        "https://hunter.io/pricing",
    ),
    ManagedToolPriceCard(
        "apollo",
        "call",
        "0.010",
        0,
        "2026-12-30",
        "https://www.apollo.io/pricing",
    ),
    ManagedToolPriceCard(
        "assemblyai",
        "call",
        "0.005",
        0,
        "2026-12-30",
        "https://www.assemblyai.com/pricing",
    ),
    ManagedToolPriceCard(
        "ipinfo",
        "call",
        "0.0005",
        0,
        "2026-12-30",
        "https://ipinfo.io/pricing",
    ),
    ManagedToolPriceCard(
        "etherscan",
        "call",
        "0.0005",
        0,
        "2026-12-30",
        "https://etherscan.io/apis",
    ),
    ManagedToolPriceCard(
        "scrapfly",
        "page",
        "0.002",
        0,
        "2026-12-30",
        "https://scrapfly.io/pricing",
    ),
    ManagedToolPriceCard(
        "scrapingant",
        "page",
        "0.002",
        0,
        "2026-12-30",
        "https://scrapingant.com/pricing/",
    ),
    ManagedToolPriceCard(
        "fireflies",
        "call",
        "0.002",
        0,
        "2026-12-30",
        "https://fireflies.ai/pricing",
    ),
    ManagedToolPriceCard(
        "mem0",
        "call",
        "0.001",
        0,
        "2026-12-30",
        "https://mem0.ai/pricing",
    ),
    ManagedToolPriceCard(
        "recraft",
        "call",
        "0.040",
        0,
        "2026-12-30",
        "https://www.recraft.ai/pricing",
    ),
    ManagedToolPriceCard(
        "together-ai",
        "call",
        "0.002",
        0,
        "2026-12-30",
        "https://www.together.ai/pricing",
    ),
    ManagedToolPriceCard(
        "fireworks-ai",
        "call",
        "0.002",
        0,
        "2026-12-30",
        "https://fireworks.ai/pricing",
    ),
    ManagedToolPriceCard(
        "cerebras-ai",
        "call",
        "0.001",
        0,
        "2026-12-30",
        "https://cerebras.ai/pricing",
    ),
    ManagedToolPriceCard(
        "frankfurter-fx",
        "query",
        "0",
        0,
        "2026-12-30",
        "https://frankfurter.dev/",
    ),
    ManagedToolPriceCard(
        "wikipedia",
        "query",
        "0",
        0,
        "2026-12-30",
        "https://en.wikipedia.org/api/rest_v1/",
    ),
    ManagedToolPriceCard(
        "nws-weather",
        "query",
        "0",
        0,
        "2026-12-30",
        "https://www.weather.gov/documentation/services-web-api",
    ),
)

_CARD_INDEX: dict[str, ManagedToolPriceCard] = {
    card.app_id: card for card in VERIFIED_MANAGED_TOOL_CARDS
}


def get_managed_tool_price_card(app_id: str) -> ManagedToolPriceCard | None:
    return _CARD_INDEX.get(str(app_id or "").strip().lower())


def get_managed_tool_price_cards_payload() -> dict[str, Any]:
    """Return the verified catalog payload for `/agentcc/internal/mcp/tool-price-cards/`."""
    cards = [card.to_gateway_dict() for card in VERIFIED_MANAGED_TOOL_CARDS]
    return {
        "schema": "tool-price-card-v1",
        "schema_version": "managed-tool-price-cards/v1",
        "count": len(cards),
        "default_markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "last_verified_at": LAST_VERIFIED_DATE,
        "cards": cards,
    }


def rate_managed_tool_call(
    app_id: str,
    *,
    is_managed: bool = True,
    vendor_units: int = 1,
    free_allowance_exhausted: bool = True,
) -> dict[str, Any]:
    """Micro-exact rating matching Go gateway `RateMCPCallExecution`."""
    dimension = "mcp_managed_calls" if is_managed else "mcp_byo_calls"
    exec_fee = 0
    if free_allowance_exhausted:
        exec_fee = (
            MANAGED_EXECUTION_FEE_MICROS if is_managed else BYO_EXECUTION_FEE_MICROS
        )
    upstream_micros = 0
    if is_managed and vendor_units > 0:
        card = get_managed_tool_price_card(app_id)
        if card is not None:
            upstream_micros = card.billed_micros_per_unit * int(vendor_units)
    return {
        "dimension": dimension,
        "units": 1,
        "execution_fee_micros": exec_fee,
        "upstream_cost_micros": upstream_micros,
        "total_billed_micros": exec_fee + upstream_micros,
    }


def sync_managed_tool_price_cards(*, cache_backend: Any = None) -> dict[str, Any]:
    """Validate all 26 verified cards for the gateway internal feed."""
    _ = cache_backend  # kept for caller compatibility; feed is served directly
    for card in VERIFIED_MANAGED_TOOL_CARDS:
        if not card.last_verified_at:
            raise ValueError(f"card {card.app_id} missing last_verified_at")
        if not card.source_url.startswith("https://"):
            raise ValueError(f"card {card.app_id} missing https source_url")
        if card.markup_bps < 0 or Decimal(card.upstream_usd_per_unit) < 0:
            raise ValueError(f"card {card.app_id} has invalid negative pricing")

    synced_at = datetime.now(UTC).isoformat()
    logger.info(
        "managed_tool_pricing_synced",
        card_count=len(VERIFIED_MANAGED_TOOL_CARDS),
        default_markup_bps=DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        synced_at=synced_at,
    )
    return {
        "status": "synced",
        "card_count": len(VERIFIED_MANAGED_TOOL_CARDS),
        "default_markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "synced_at": synced_at,
    }


@dataclass(frozen=True)
class ResolvedManagedToolRate(ManagedToolPriceCard):
    """A price card tagged with where it was resolved from.

    ``source`` is ``db_tool_override``, ``db_default`` or ``code_default``.
    """

    source: str = "code_default"
    max_usd_per_call: str | None = None

    @property
    def max_micros_per_call(self) -> int | None:
        if self.max_usd_per_call is None:
            return None
        cap = Decimal(self.max_usd_per_call)
        if cap < Decimal("0"):
            return None
        return int(
            (cap * Decimal("1000000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    def compute_call_costs(self, units: int | float | Decimal = 1) -> dict[str, int]:
        qty = max(Decimal("0"), Decimal(str(units)))
        upstream = int(
            (Decimal(self.upstream_micros_per_unit) * qty).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        cap_micros = self.max_micros_per_call
        if cap_micros is not None and upstream > cap_micros:
            upstream = cap_micros
        billed, delta = apply_markup_micros(upstream, self.markup_bps)
        return {
            "upstream_cost_micros": upstream,
            "billed_cost_micros": billed,
            "markup_micros": delta,
            "markup_bps": int(self.markup_bps),
        }


class ToolRateEntry(TypedDict, total=False):
    app_id: str
    tool_name: str
    unit: str
    upstream_usd_per_unit: Decimal | int | float | str
    markup_bps: int
    free_on_failure: bool
    max_usd_per_call: Decimal | int | float | str | None
    vendor_pricing_url: str
    last_verified_at: datetime | str | None
    price_effective_until: datetime | str | None
    notes: str


class SyncRatesSummary(TypedDict):
    created: int
    updated: int
    skipped_custom: int
    stale: list[str]


def is_rate_row_expired(row: ManagedToolPriceRate, now: datetime) -> bool:
    return row.price_effective_until is not None and row.price_effective_until <= now


def active_rate_rows(
    app_id: str, tool_name: str, *, now: datetime
) -> dict[str, ManagedToolPriceRate]:
    """Return active, non-expired DB rates for ``app_id`` keyed by ``tool_name``.

    Holds the per-tool row (when ``tool_name`` is given) and the connector
    default (key ``""``). Any lookup failure is logged and yields no rows, so
    callers fall back to the verified code defaults instead of failing a settlement.
    """
    clean_tool = (tool_name or "").strip()
    tool_keys = [clean_tool, ""] if clean_tool else [""]
    rows_by_tool: dict[str, ManagedToolPriceRate] = {}
    try:
        for row in ManagedToolPriceRate.objects.filter(
            app_id=(app_id or "").strip().lower(),
            tool_name__in=tool_keys,
            is_active=True,
        ):
            if not is_rate_row_expired(row, now):
                rows_by_tool[row.tool_name] = row
    except Exception:  # noqa: BLE001 - settlement must price from verified code defaults when the rate table is unreadable
        logger.exception(
            "managed_tool_rate_db_lookup_failed",
            app_id=app_id,
            tool_name=clean_tool,
        )
    return rows_by_tool


def resolve_managed_tool_rate(
    app_id: str,
    tool_name: str = "",
    *,
    at: Any = None,
    now: datetime | None = None,
) -> ResolvedManagedToolRate | None:
    """Resolve the active managed-tool rate for ``ee.usage.services.tool_credit_settlement``.

    Precedence: active, non-expired DB rate for the tool, then the connector's
    DB default, then the verified code default card. An expired DB rate is
    never served. ``now`` (or ``at``) pins the evaluation time.
    """
    clean_tool = (tool_name or "").strip()
    rows = active_rate_rows(app_id, clean_tool, now=now or at or timezone.now())
    row = rows.get(clean_tool) if clean_tool else None
    source = "db_tool_override"
    if row is None:
        row = rows.get("")
        source = "db_default"
    if row is not None:
        return ResolvedManagedToolRate(
            app_id=row.app_id,
            unit=row.unit,
            upstream_usd_per_unit=str(row.upstream_usd_per_unit),
            markup_bps=int(row.markup_bps),
            last_verified_at=row.last_verified_at.isoformat(),
            source_url=row.vendor_pricing_url,
            free_on_failure=bool(row.free_on_failure),
            source=source,
            max_usd_per_call=(
                str(row.max_usd_per_call) if row.max_usd_per_call is not None else None
            ),
        )
    card = get_managed_tool_price_card(app_id)
    return None if card is None else ResolvedManagedToolRate(**asdict(card))


def _parse_optional_dt(value: datetime | str | None) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _quantize_usd(value: Decimal | int | float | str) -> Decimal:
    """Round to the column's 6 decimal places, keeping the sign so validation rejects negatives."""
    return Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def sync_managed_tool_rates(
    entries: Iterable[ToolRateEntry],
    *,
    force: bool = False,
    now: datetime | None = None,
) -> SyncRatesSummary:
    """Atomically upsert ``ManagedToolPriceRate`` rows from ``entries``.

    Every row is validated with ``full_clean`` before it is saved, so a negative
    upstream price or an out-of-range markup is rejected instead of stored as
    free. Preserves rows with ``is_custom_override=True`` unless ``force=True``.
    """
    effective_now = now or timezone.now()
    created = 0
    updated = 0
    skipped_custom = 0

    with transaction.atomic():
        for raw in entries:
            app_id = str(raw.get("app_id") or "").strip().lower()
            if not app_id:
                continue
            tool_name = str(raw.get("tool_name") or "").strip()
            unit = (
                str(raw.get("unit") or ManagedToolPriceRate.Unit.CALL).strip().lower()
            )

            upstream_usd = _quantize_usd(raw.get("upstream_usd_per_unit", Decimal("0")))
            markup_bps = int(raw.get("markup_bps", DEFAULT_MANAGED_TOOL_MARKUP_BPS))
            if markup_bps < 0 or markup_bps > 50000:
                raise ValueError(
                    f"markup_bps out of range (0..50000) for {app_id}/{tool_name}: {markup_bps}"
                )

            max_usd_raw = raw.get("max_usd_per_call")
            max_usd = None if max_usd_raw is None else _quantize_usd(max_usd_raw)
            free_on_failure = bool(raw.get("free_on_failure", True))
            vendor_url = str(raw.get("vendor_pricing_url") or "").strip()
            verified_at = (
                _parse_optional_dt(raw.get("last_verified_at")) or effective_now
            )
            effective_until = _parse_optional_dt(raw.get("price_effective_until"))
            notes = str(raw.get("notes") or "")

            existing = (
                ManagedToolPriceRate.objects.select_for_update()
                .filter(app_id=app_id, tool_name=tool_name)
                .first()
            )
            if existing is None:
                row = ManagedToolPriceRate(
                    app_id=app_id,
                    tool_name=tool_name,
                    is_active=True,
                    is_custom_override=False,
                    notes=notes,
                )
                created += 1
            elif existing.is_custom_override and not force:
                skipped_custom += 1
                continue
            else:
                row = existing
                row.is_active = True
                if force:
                    row.is_custom_override = False
                if notes:
                    row.notes = notes
                updated += 1

            row.unit = unit
            row.upstream_usd_per_unit = upstream_usd
            row.markup_bps = markup_bps
            row.free_on_failure = free_on_failure
            row.max_usd_per_call = max_usd
            row.vendor_pricing_url = vendor_url
            row.last_verified_at = verified_at
            row.price_effective_until = effective_until
            row.full_clean(validate_unique=False, validate_constraints=False)
            row.save()

        stale = [
            f"{row.app_id}/{row.tool_name}" if row.tool_name else row.app_id
            for row in ManagedToolPriceRate.objects.filter(
                is_active=True,
                price_effective_until__isnull=False,
                price_effective_until__lte=effective_now,
            ).order_by("app_id", "tool_name")
        ]

    return {
        "created": created,
        "updated": updated,
        "skipped_custom": skipped_custom,
        "stale": stale,
    }


def get_managed_pricing_summary(app_id: str) -> dict[str, Any] | None:
    """Return ``managed_pricing`` summary dict for a connector card, or None."""
    rate = resolve_managed_tool_rate(app_id)
    if rate is None:
        return None
    billed_usd = Decimal(rate.billed_micros_per_unit) / Decimal("1000000")
    return {
        "upstream_usd_per_unit": str(rate.upstream_usd_per_unit),
        "billed_usd_per_unit": f"{billed_usd:.6f}",
        "unit": rate.unit,
        "markup_bps": int(rate.markup_bps),
        "free_on_failure": bool(rate.free_on_failure),
        "last_verified_at": rate.last_verified_at,
        "vendor_pricing_url": rate.source_url,
    }
