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

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import structlog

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

    def to_gateway_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "upstream_usd_per_unit": float(Decimal(self.upstream_usd_per_unit)),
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
)

_CARD_INDEX: dict[str, ManagedToolPriceCard] = {
    card.app_id: card for card in VERIFIED_MANAGED_TOOL_CARDS
}


def get_managed_tool_price_card(app_id: str) -> ManagedToolPriceCard | None:
    return _CARD_INDEX.get(str(app_id or "").strip().lower())


def get_managed_tool_price_cards_payload() -> dict[str, Any]:
    """Return the verified catalog payload for `/agentcc/internal/mcp/tool-price-cards/`."""
    return {
        "schema_version": "managed-tool-price-cards/v1",
        "default_markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "last_verified_at": LAST_VERIFIED_DATE,
        "cards": [card.to_gateway_dict() for card in VERIFIED_MANAGED_TOOL_CARDS],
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
    """Validate all 26 cards and refresh the cached gateway feed (OME-1596 AC3)."""
    for card in VERIFIED_MANAGED_TOOL_CARDS:
        if not card.last_verified_at:
            raise ValueError(f"card {card.app_id} missing last_verified_at")
        if not card.source_url.startswith("https://"):
            raise ValueError(f"card {card.app_id} missing https source_url")
        if card.markup_bps < 0 or Decimal(card.upstream_usd_per_unit) < 0:
            raise ValueError(f"card {card.app_id} has invalid negative pricing")

    payload = get_managed_tool_price_cards_payload()
    synced_at = datetime.now(UTC).isoformat()
    payload["synced_at"] = synced_at

    if cache_backend is None:
        try:
            from django.core.cache import cache as django_cache

            cache_backend = django_cache
        except Exception as exc:  # noqa: BLE001 - best-effort cache refresh
            logger.warning("managed_tool_pricing_cache_unavailable", error=str(exc))

    if cache_backend is not None:
        try:
            cache_backend.set(
                "agentcc:managed_tool_price_cards:v1", payload, timeout=86400
            )
        except Exception as exc:  # noqa: BLE001 - cache backend failure must not hide payload
            logger.warning("managed_tool_pricing_cache_write_failed", error=str(exc))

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


def resolve_managed_tool_rate(
    app_id: str,
    tool_name: str = "",
    *,
    at: Any = None,
) -> dict[str, Any] | None:
    """Resolve the active managed-tool rate for ``ee.usage.services.tool_credit_settlement``."""
    del tool_name, at
    card = get_managed_tool_price_card(app_id)
    if card is None:
        return None
    from decimal import Decimal

    upstream_usd = Decimal(str(card.upstream_usd_per_unit))
    upstream_micros = int((upstream_usd * Decimal("1000000")).quantize(Decimal("1")))
    billed_micros = int(
        (
            upstream_usd
            * (Decimal("1") + Decimal(card.markup_bps) / Decimal("10000"))
            * Decimal("1000000")
        ).quantize(Decimal("1"))
    )
    return {
        "app_id": card.app_id,
        "unit": card.unit,
        "upstream_usd_per_unit": str(upstream_usd),
        "upstream_micros_per_unit": upstream_micros,
        "billed_micros_per_unit": billed_micros,
        "markup_bps": int(card.markup_bps),
        "free_on_failure": True,
        "cost_source": "verified_catalog",
        "last_verified_at": card.last_verified_at,
        "source_url": card.source_url,
    }
