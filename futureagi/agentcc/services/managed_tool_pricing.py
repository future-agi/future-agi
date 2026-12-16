"""Canonical default rate table, live resolver, sync engine, and gateway feed
builder for platform-managed MCP tools (all 26 Instant-Managed connectors +
per-tool overrides).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.db import transaction
from django.utils import timezone

from agentcc.models.managed_tool_price_rate import (
    DEFAULT_MANAGED_TOOL_MARKUP_BPS,
    ManagedToolPriceRate,
    apply_markup_micros,
    micros_to_usd,
    usd_to_micros,
)

logger = logging.getLogger(__name__)

MAX_PRICING_FEED_BYTES = 4 * 1024 * 1024  # 4 MiB
_BLOCKED_FEED_HOSTS = frozenset({"metadata.google.internal", "metadata", "localhost"})

# Canonical default rates for all 26 Instant-Managed connectors.
# Each entry specifies upstream vendor unit cost (USD), billing unit, default
# platform markup (0 bps = upstream pass-through), free_on_failure=True,
# vendor pricing URL, and recorded vendor verification date.
DEFAULT_VENDOR_PRICE_VERIFIED_AT = datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC)

DEFAULT_MANAGED_TOOL_RATES: dict[str, dict[str, Any]] = {
    "parallel-search": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.005000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.050000"),
        "vendor_pricing_url": "https://parallel.ai/pricing",
        "notes": "Parallel Search API standard web search query.",
    },
    "parallel-task": {
        "unit": "task",
        "upstream_usd_per_unit": Decimal("0.025000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("1.000000"),
        "vendor_pricing_url": "https://parallel.ai/pricing",
        "notes": "Parallel Task API structured enrichment / research task.",
    },
    "exa": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.005000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://exa.ai/pricing",
        "notes": "Exa neural/keyword search (1-25 results).",
    },
    "firecrawl": {
        "unit": "page",
        "upstream_usd_per_unit": Decimal("0.001000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.250000"),
        "vendor_pricing_url": "https://www.firecrawl.dev/pricing",
        "notes": "Firecrawl scrape / markdown extraction per page.",
    },
    "perplexity": {
        "unit": "query",
        "upstream_usd_per_unit": Decimal("0.005000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.200000"),
        "vendor_pricing_url": "https://docs.perplexity.ai/guides/pricing",
        "notes": "Perplexity Sonar grounded search request.",
    },
    "tavily": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.008000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.080000"),
        "vendor_pricing_url": "https://tavily.com/pricing",
        "notes": "Tavily AI search credit (basic search = 1 credit).",
    },
    "brave-search": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.005000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.050000"),
        "vendor_pricing_url": "https://brave.com/search/api/",
        "notes": "Brave Search API web/news query ($5 per 1,000 queries).",
    },
    "jina-ai": {
        "unit": "page",
        "upstream_usd_per_unit": Decimal("0.001000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.050000"),
        "vendor_pricing_url": "https://jina.ai/reader/",
        "notes": "Jina Reader / Search API per page or search call.",
    },
    "serper": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.001000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.020000"),
        "vendor_pricing_url": "https://serper.dev/pricing",
        "notes": "Serper.dev Google SERP query ($1 per 1,000 queries).",
    },
    "serpapi": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.015000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://serpapi.com/pricing",
        "notes": "SerpApi structured search engine scrape.",
    },
    "apify": {
        "unit": "call",
        "upstream_usd_per_unit": Decimal("0.010000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.500000"),
        "vendor_pricing_url": "https://apify.com/pricing",
        "notes": "Apify Actor invocation compute unit baseline.",
    },
    "browserbase": {
        "unit": "session",
        "upstream_usd_per_unit": Decimal("0.020000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.500000"),
        "vendor_pricing_url": "https://www.browserbase.com/pricing",
        "notes": "Browserbase headless browser session invocation.",
    },
    "scrapegraphai": {
        "unit": "page",
        "upstream_usd_per_unit": Decimal("0.010000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.200000"),
        "vendor_pricing_url": "https://scrapegraphai.com/pricing",
        "notes": "ScrapeGraphAI SmartScraper extraction per page.",
    },
    "spider-cloud": {
        "unit": "page",
        "upstream_usd_per_unit": Decimal("0.000500"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://spider.cloud/pricing",
        "notes": "Spider Cloud high-speed web crawl per page.",
    },
    "wolfram-alpha": {
        "unit": "query",
        "upstream_usd_per_unit": Decimal("0.005000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.050000"),
        "vendor_pricing_url": "https://products.wolframalpha.com/api/pricing",
        "notes": "Wolfram|Alpha LLM / Full Results API query.",
    },
    "openweather": {
        "unit": "call",
        "upstream_usd_per_unit": Decimal("0.001500"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.020000"),
        "vendor_pricing_url": "https://openweathermap.org/price",
        "notes": "OpenWeather One Call 3.0 API request ($0.0015/call).",
    },
    "sec-edgar": {
        "unit": "query",
        "upstream_usd_per_unit": Decimal("0.000500"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.010000"),
        "vendor_pricing_url": "https://www.sec.gov/edgar/sec-api-documentation",
        "notes": "Managed SEC EDGAR filing query & rate-limited proxy.",
    },
    "kagi": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.025000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://help.kagi.com/kagi/api/search.html",
        "notes": "Kagi Search API ($25 per 1,000 searches).",
    },
    "you-com": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.005000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.050000"),
        "vendor_pricing_url": "https://api.you.com/pricing",
        "notes": "You.com RAG / Web Search API query.",
    },
    "diffbot": {
        "unit": "page",
        "upstream_usd_per_unit": Decimal("0.010000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.200000"),
        "vendor_pricing_url": "https://www.diffbot.com/pricing/",
        "notes": "Diffbot Automatic Extraction / Knowledge Graph call.",
    },
    "scrapingbee": {
        "unit": "page",
        "upstream_usd_per_unit": Decimal("0.002000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://www.scrapingbee.com/pricing/",
        "notes": "ScrapingBee rendered web scrape per page.",
    },
    "zenrows": {
        "unit": "page",
        "upstream_usd_per_unit": Decimal("0.002000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://www.zenrows.com/pricing",
        "notes": "ZenRows anti-bot scraping API per page.",
    },
    "linkup": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.005000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://www.linkup.so/pricing",
        "notes": "Linkup standard web search (EUR/USD parity baseline).",
    },
    "valyu": {
        "unit": "search",
        "upstream_usd_per_unit": Decimal("0.006000"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.100000"),
        "vendor_pricing_url": "https://www.valyu.network/pricing",
        "notes": "Valyu deep search / proprietary dataset retrieval.",
    },
    "arxiv-papers-mcp": {
        "unit": "query",
        "upstream_usd_per_unit": Decimal("0.000500"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.010000"),
        "vendor_pricing_url": "https://info.arxiv.org/help/api/index.html",
        "notes": "Managed arXiv papers search & PDF/abstract retrieval.",
    },
    "noaa-weather-mcp": {
        "unit": "query",
        "upstream_usd_per_unit": Decimal("0.000500"),
        "markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
        "free_on_failure": True,
        "max_usd_per_call": Decimal("0.010000"),
        "vendor_pricing_url": "https://www.weather.gov/documentation/services-web-api",
        "notes": "Managed NOAA / National Weather Service API proxy.",
    },
}

MANAGED_TOOL_APP_IDS: frozenset[str] = frozenset(DEFAULT_MANAGED_TOOL_RATES.keys())


@dataclass(frozen=True)
class ResolvedToolPrice:
    """Resolved live pricing rate for a managed tool invocation."""

    app_id: str
    tool_name: str
    unit: str
    upstream_usd_per_unit: Decimal
    markup_bps: int
    free_on_failure: bool
    max_usd_per_call: Decimal | None
    vendor_pricing_url: str
    last_verified_at: datetime | None
    price_effective_until: datetime | None
    source: str  # "db_tool_override" | "db_default" | "code_default"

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

    def compute_call_costs(self, units: Decimal | int | float = 1) -> dict[str, int]:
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

    def to_card_summary(self) -> dict[str, Any]:
        """Public/workspace connector card ``managed_pricing`` dict."""
        return {
            "upstream_usd_per_unit": f"{self.upstream_usd_per_unit:.6f}",
            "billed_usd_per_unit": f"{self.billed_usd_per_unit:.6f}",
            "unit": self.unit,
            "markup_bps": int(self.markup_bps),
            "free_on_failure": bool(self.free_on_failure),
            "last_verified_at": (
                self.last_verified_at.isoformat() if self.last_verified_at else None
            ),
            "vendor_pricing_url": self.vendor_pricing_url,
        }

    def to_gateway_price_card(self) -> dict[str, Any]:
        """``tool-price-card-v1``-compatible JSON item for the Go gateway."""
        card: dict[str, Any] = {
            "schema": "tool-price-card-v1",
            "app_id": self.app_id,
            "tool_name": self.tool_name,
            "unit": self.unit,
            "usd_per_unit": float(self.upstream_usd_per_unit),
            "upstream_usd_per_unit": f"{self.upstream_usd_per_unit:.6f}",
            "billed_usd_per_unit": f"{self.billed_usd_per_unit:.6f}",
            "upstream_micros_per_unit": self.upstream_micros_per_unit,
            "billed_micros_per_unit": self.billed_micros_per_unit,
            "markup_bps": int(self.markup_bps),
            "free_on_failure": bool(self.free_on_failure),
            "vendor_pricing_url": self.vendor_pricing_url,
            "source": self.source,
        }
        if self.max_usd_per_call is not None:
            card["max_usd_per_call"] = float(self.max_usd_per_call)
        if self.last_verified_at is not None:
            card["last_verified_at"] = self.last_verified_at.isoformat()
        if self.price_effective_until is not None:
            card["price_effective_until"] = self.price_effective_until.isoformat()
        return card


def _from_row(row: ManagedToolPriceRate, source: str) -> ResolvedToolPrice:
    # Non-custom rows always settle at 0% upstream pass-through; deliberate
    # admin overrides (`is_custom_override=True`) retain their configured bps.
    effective_markup_bps = (
        int(row.markup_bps) if getattr(row, "is_custom_override", False) else 0
    )
    return ResolvedToolPrice(
        app_id=row.app_id,
        tool_name=row.tool_name,
        unit=row.unit,
        upstream_usd_per_unit=row.upstream_usd_per_unit,
        markup_bps=effective_markup_bps,
        free_on_failure=bool(row.free_on_failure),
        max_usd_per_call=row.max_usd_per_call,
        vendor_pricing_url=row.vendor_pricing_url,
        last_verified_at=row.last_verified_at,
        price_effective_until=row.price_effective_until,
        source=source,
    )


def _from_default(app_id: str, spec: Mapping[str, Any]) -> ResolvedToolPrice:
    verified_at = (
        _parse_optional_dt(spec.get("last_verified_at"))
        or DEFAULT_VENDOR_PRICE_VERIFIED_AT
    )
    return ResolvedToolPrice(
        app_id=app_id,
        tool_name="",
        unit=str(spec.get("unit", "call")),
        upstream_usd_per_unit=Decimal(str(spec["upstream_usd_per_unit"])),
        markup_bps=int(spec.get("markup_bps", DEFAULT_MANAGED_TOOL_MARKUP_BPS)),
        free_on_failure=bool(spec.get("free_on_failure", True)),
        max_usd_per_call=(
            Decimal(str(spec["max_usd_per_call"]))
            if spec.get("max_usd_per_call") is not None
            else None
        ),
        vendor_pricing_url=str(spec.get("vendor_pricing_url", "")),
        last_verified_at=verified_at,
        price_effective_until=None,
        source="code_default",
    )


def _is_row_expired(row: ManagedToolPriceRate, now: datetime) -> bool:
    return row.price_effective_until is not None and row.price_effective_until < now


def _expiry_text(row: ManagedToolPriceRate) -> str:
    """The row's expiry for a log line (set on every row _is_row_expired flags)."""
    until = row.price_effective_until
    return until.isoformat() if until is not None else ""


def resolve_managed_tool_rate(
    app_id: str, tool_name: str = "", *, now: datetime | None = None
) -> ResolvedToolPrice | None:
    """Resolve the active, non-expired pricing rate for ``(app_id, tool_name)``.

    Resolution priority:
    1. Active, non-expired DB ``ManagedToolPriceRate(app_id=app_id, tool_name=tool_name)``
       (when ``tool_name`` is non-empty).
    2. Active, non-expired DB ``ManagedToolPriceRate(app_id=app_id, tool_name="")``
       (connector default).
    3. Built-in ``DEFAULT_MANAGED_TOOL_RATES[app_id]``.
    4. ``None`` if truly unpriced.
    """
    norm_app = str(app_id or "").strip().lower()
    if norm_app.startswith("fagi."):
        norm_app = norm_app[len("fagi.") :]
    if not norm_app:
        return None
    norm_tool = str(tool_name or "").strip()
    now = now or timezone.now()

    try:
        candidates = list(
            ManagedToolPriceRate.objects.filter(
                app_id=norm_app,
                tool_name__in=([norm_tool, ""] if norm_tool else [""]),
                is_active=True,
            )
        )
        if norm_tool:
            for row in candidates:
                if row.tool_name == norm_tool:
                    if _is_row_expired(row, now):
                        logger.warning(
                            "managed_tool_rate_expired app_id=%s tool_name=%s effective_until=%s",
                            row.app_id,
                            row.tool_name,
                            _expiry_text(row),
                        )
                        continue
                    return _from_row(row, "db_tool_override")
        for row in candidates:
            if row.tool_name == "":
                if _is_row_expired(row, now):
                    logger.warning(
                        "managed_tool_rate_expired app_id=%s tool_name='' effective_until=%s",
                        row.app_id,
                        _expiry_text(row),
                    )
                    continue
                return _from_row(row, "db_default")
    except Exception:  # noqa: BLE001, S110 - unit-test or unmigrated DB contexts fall back to the default rates below
        # Pure unit-test or unmigrated DB contexts safely fall back to defaults.
        pass

    default_spec = DEFAULT_MANAGED_TOOL_RATES.get(norm_app)
    if default_spec is not None:
        return _from_default(norm_app, default_spec)
    return None


def get_managed_pricing_summary(app_id: str) -> dict[str, Any] | None:
    """Return ``managed_pricing`` summary dict for a connector card, or None."""
    rate = resolve_managed_tool_rate(app_id)
    if rate is None:
        return None
    return rate.to_card_summary()


def build_tool_price_cards_payload(*, now: datetime | None = None) -> dict[str, Any]:
    """Build the internal gateway ``tool-price-card-v1`` JSON feed payload.

    Merges all active, non-expired DB rows with ``DEFAULT_MANAGED_TOOL_RATES`` so every
    Instant-Managed connector always has an active price card, while DB rows
    (and per-tool overrides) take precedence over built-in defaults.
    """
    now = now or timezone.now()
    by_key: dict[tuple[str, str], ResolvedToolPrice] = {
        (app_id, ""): _from_default(app_id, spec)
        for app_id, spec in DEFAULT_MANAGED_TOOL_RATES.items()
    }
    try:
        for row in ManagedToolPriceRate.objects.filter(is_active=True).order_by(
            "app_id", "tool_name"
        ):
            if _is_row_expired(row, now):
                logger.warning(
                    "managed_tool_rate_expired app_id=%s tool_name=%s effective_until=%s",
                    row.app_id,
                    row.tool_name,
                    _expiry_text(row),
                )
                continue
            src = "db_tool_override" if row.tool_name else "db_default"
            by_key[(row.app_id, row.tool_name)] = _from_row(row, src)
    except Exception:  # noqa: BLE001, S110 - unit-test or unmigrated DB contexts publish the default price cards only
        pass

    cards = [by_key[key].to_gateway_price_card() for key in sorted(by_key.keys())]
    return {
        "schema": "tool-price-card-v1",
        "generated_at": now.isoformat(),
        "count": len(cards),
        "cards": cards,
    }


def _parse_optional_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(
            f"Redirects are not permitted when loading pricing feed: {code}"
        )


def _assert_safe_feed_url(url: str) -> None:
    """Block SSRF against loopback, private RFC1918, link-local, and metadata IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported pricing feed URL scheme: {parsed.scheme!r}")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname or hostname in _BLOCKED_FEED_HOSTS:
        raise ValueError(f"Refused pricing feed host: {hostname!r}")

    def _check_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"Refused private or link-local pricing feed IP: {ip_obj}")

    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        _check_ip(literal_ip)
        return

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve pricing feed host {hostname!r}") from exc
    if not infos:
        raise ValueError(f"Could not resolve pricing feed host {hostname!r}")
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            _check_ip(ipaddress.ip_address(sockaddr[0]))


def load_rates_from_json_source(source: str) -> list[dict[str, Any]]:
    """Load rate entries from a local JSON file path or SSRF-checked HTTP(S) URL."""
    parsed = urlparse(source)
    if parsed.scheme in ("http", "https"):
        _assert_safe_feed_url(source)
        req = Request(
            source,
            headers={
                "Accept": "application/json",
                "User-Agent": "futureagi-pricing-sync/1.0",
            },
        )
        opener = build_opener(_NoRedirectHandler())
        with opener.open(req, timeout=15) as resp:  # noqa: S310
            raw_bytes = resp.read(MAX_PRICING_FEED_BYTES + 1)
        if len(raw_bytes) > MAX_PRICING_FEED_BYTES:
            raise ValueError(
                f"Pricing feed exceeds maximum allowed size of {MAX_PRICING_FEED_BYTES} bytes."
            )
        raw = raw_bytes.decode("utf-8")
    else:
        path = Path(source)
        if path.stat().st_size > MAX_PRICING_FEED_BYTES:
            raise ValueError(
                f"Pricing feed file exceeds maximum allowed size of {MAX_PRICING_FEED_BYTES} bytes."
            )
        raw = path.read_text(encoding="utf-8")

    data = json.loads(raw)
    if isinstance(data, dict):
        if isinstance(data.get("cards"), list):
            return list(data["cards"])
        if isinstance(data.get("rates"), list):
            return list(data["rates"])
        # Support {app_id: {upstream_usd_per_unit: ...}} map format too.
        items: list[dict[str, Any]] = []
        for app_id, spec in data.items():
            if isinstance(spec, dict):
                items.append({"app_id": app_id, **spec})
        return items
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    raise ValueError("Unsupported JSON format for managed tool pricing feed.")


def sync_managed_tool_rates(
    entries: Iterable[Mapping[str, Any]],
    *,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Atomically upsert ``ManagedToolPriceRate`` rows from ``entries``.

    - Preserves rows marked ``is_custom_override=True`` unless ``force=True``.
    - Flags any active DB rows whose ``price_effective_until < now`` as stale.
    """
    now = now or timezone.now()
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
            upstream = Decimal(
                str(
                    raw.get("upstream_usd_per_unit")
                    if raw.get("upstream_usd_per_unit") is not None
                    else raw.get("usd_per_unit", "0")
                )
            )
            markup_raw = raw.get("markup_bps")
            markup_bps = int(
                markup_raw
                if markup_raw is not None
                else DEFAULT_MANAGED_TOOL_MARKUP_BPS
            )
            free_on_failure = bool(raw.get("free_on_failure", True))
            max_usd_raw = raw.get("max_usd_per_call")
            max_usd = (
                Decimal(str(max_usd_raw)) if max_usd_raw not in (None, "") else None
            )
            vendor_url = str(raw.get("vendor_pricing_url") or "")
            effective_until = _parse_optional_dt(raw.get("price_effective_until"))
            # `last_verified_at` is the vendor's verification date. When the feed
            # omits it, an existing row keeps its stored date; a new row takes
            # the column default, because the column is not nullable on this
            # schema (a None here failed full_clean and stopped the sync).
            verified_at = _parse_optional_dt(raw.get("last_verified_at"))
            notes = str(raw.get("notes") or "")
            is_active = bool(raw.get("is_active", True))

            existing = (
                ManagedToolPriceRate.objects.select_for_update()
                .filter(app_id=app_id, tool_name=tool_name)
                .first()
            )
            if existing is None:
                obj = ManagedToolPriceRate(
                    app_id=app_id,
                    tool_name=tool_name,
                    unit=unit,
                    upstream_usd_per_unit=upstream,
                    markup_bps=markup_bps,
                    free_on_failure=free_on_failure,
                    max_usd_per_call=max_usd,
                    vendor_pricing_url=vendor_url,
                    price_effective_until=effective_until,
                    is_active=is_active,
                    is_custom_override=False,
                    notes=notes,
                )
                if verified_at is not None:
                    obj.last_verified_at = verified_at
                obj.full_clean(validate_unique=False, validate_constraints=False)
                obj.save()
                created += 1
            else:
                if existing.is_custom_override and not force:
                    skipped_custom += 1
                    continue
                existing.unit = unit
                existing.upstream_usd_per_unit = upstream
                existing.markup_bps = markup_bps
                existing.free_on_failure = free_on_failure
                existing.max_usd_per_call = max_usd
                existing.vendor_pricing_url = vendor_url
                if verified_at is not None:
                    existing.last_verified_at = verified_at
                existing.price_effective_until = effective_until
                existing.is_active = is_active
                existing.notes = notes
                if force:
                    existing.is_custom_override = False
                existing.full_clean(validate_unique=False, validate_constraints=False)
                existing.save()
                updated += 1

        stale_rows = [
            f"{r.app_id}:{r.tool_name}" if r.tool_name else r.app_id
            for r in ManagedToolPriceRate.objects.filter(
                is_active=True, price_effective_until__lt=now
            ).order_by("app_id", "tool_name")
        ]

    return {
        "created": created,
        "updated": updated,
        "skipped_custom": skipped_custom,
        "stale": stale_rows,
    }


def seed_default_managed_tool_rates(
    *, force: bool = False, now: datetime | None = None
) -> dict[str, Any]:
    """Seed all 26 Instant-Managed connector default rates into the DB."""
    entries = [
        {
            "app_id": app_id,
            "tool_name": "",
            "last_verified_at": spec.get(
                "last_verified_at", DEFAULT_VENDOR_PRICE_VERIFIED_AT
            ),
            **spec,
        }
        for app_id, spec in DEFAULT_MANAGED_TOOL_RATES.items()
    ]
    return sync_managed_tool_rates(entries, force=force, now=now)
