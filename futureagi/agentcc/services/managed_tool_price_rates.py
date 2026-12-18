"""DB-backed price rate resolution and synchronization for managed MCP tools.

Builds on the verified 26-vendor baseline in ``agentcc.services.managed_tool_pricing``
while allowing live ``ManagedToolPriceRate`` rows (connector defaults and per-tool
overrides) to be seeded, synced from a JSON feed, and served to internal callers.
"""

from __future__ import annotations

import ipaddress
import json
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

import structlog
from django.db import DatabaseError
from django.utils import timezone

from agentcc.models.managed_tool_price_rate import (
    ManagedToolPriceRate,
    ToolPriceCardPayloadItem,
    apply_markup_micros,
    micros_to_usd,
)
from agentcc.services.managed_tool_pricing import (
    VERIFIED_MANAGED_TOOL_CARDS,
    ManagedToolPriceCard,
    SyncRatesSummary,
    ToolRateEntry,
    active_rate_rows,
    is_rate_row_expired,
    sync_managed_tool_rates,
)

logger = structlog.get_logger(__name__)

_BLOCKED_FEED_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
        "169.254.169.254",
    }
)
_FEED_TIMEOUT_SECONDS = 15
_MAX_FEED_BYTES = 2 * 1024 * 1024


class ToolPriceCardsFeedPayload(TypedDict):
    schema: str
    generated_at: str
    count: int
    cards: list[ToolPriceCardPayloadItem]


@dataclass(frozen=True)
class ResolvedToolPrice:
    """Resolved per-unit price rate for a managed MCP connector or tool."""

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
    source: str

    def to_gateway_price_card(self) -> ToolPriceCardPayloadItem:
        return {
            "app_id": self.app_id,
            "tool_name": self.tool_name,
            "unit": self.unit,
            "upstream_micros": self.upstream_micros,
            "billed_micros": self.billed_micros,
            "markup_micros": self.markup_micros,
            "markup_bps": self.markup_bps,
            "free_on_failure": self.free_on_failure,
            "max_micros_per_call": self.max_micros_per_call,
            "vendor_pricing_url": self.vendor_pricing_url,
            "last_verified_at": self.last_verified_at,
            "price_effective_until": self.price_effective_until,
        }


def _from_row(row: ManagedToolPriceRate, source: str) -> ResolvedToolPrice:
    upstream_micros = row.upstream_micros_per_unit
    billed_micros, delta_micros = apply_markup_micros(upstream_micros, row.markup_bps)
    return ResolvedToolPrice(
        app_id=row.app_id,
        tool_name=row.tool_name,
        unit=row.unit,
        upstream_micros=upstream_micros,
        billed_micros=billed_micros,
        markup_micros=delta_micros,
        markup_bps=int(row.markup_bps),
        free_on_failure=bool(row.free_on_failure),
        max_micros_per_call=row.max_micros_per_call,
        vendor_pricing_url=row.vendor_pricing_url,
        last_verified_at=(
            row.last_verified_at.isoformat() if row.last_verified_at else None
        ),
        price_effective_until=(
            row.price_effective_until.isoformat() if row.price_effective_until else None
        ),
        source=source,
    )


def _from_verified_card(card: ManagedToolPriceCard) -> ResolvedToolPrice:
    billed_micros, delta_micros = apply_markup_micros(
        card.upstream_micros_per_unit, card.markup_bps
    )
    return ResolvedToolPrice(
        app_id=card.app_id,
        tool_name="",
        unit=card.unit,
        upstream_micros=card.upstream_micros_per_unit,
        billed_micros=billed_micros,
        markup_micros=delta_micros,
        markup_bps=card.markup_bps,
        free_on_failure=card.free_on_failure,
        max_micros_per_call=None,
        vendor_pricing_url=card.source_url,
        last_verified_at=card.last_verified_at,
        price_effective_until=None,
        source="code_default",
    )


def resolve_managed_tool_price_rate(
    app_id: str,
    tool_name: str = "",
    *,
    now: datetime | None = None,
) -> ResolvedToolPrice | None:
    """Resolve the active price rate for ``app_id`` (and optional ``tool_name``).

    Precedence:
    1. Active, non-expired DB ``ManagedToolPriceRate(app_id, tool_name)``
    2. Active, non-expired DB ``ManagedToolPriceRate(app_id, tool_name="")``
    3. Verified built-in default card in ``VERIFIED_MANAGED_TOOL_CARDS``.
    """
    clean_app = (app_id or "").strip().lower()
    if not clean_app:
        return None
    clean_tool = (tool_name or "").strip()
    effective_now = now or timezone.now()

    rows_by_tool = active_rate_rows(clean_app, clean_tool, now=effective_now)

    if clean_tool and clean_tool in rows_by_tool:
        return _from_row(rows_by_tool[clean_tool], "db_tool_override")
    if "" in rows_by_tool:
        return _from_row(rows_by_tool[""], "db_default")

    for card in VERIFIED_MANAGED_TOOL_CARDS:
        if card.app_id == clean_app:
            return _from_verified_card(card)
    return None


def build_tool_price_cards_payload(
    *, now: datetime | None = None
) -> ToolPriceCardsFeedPayload:
    """Build the internal gateway ``tool-price-card-v1`` JSON feed payload.

    Merges active, non-expired DB rows over the verified 26-vendor baseline so
    every managed connector has an active price card while DB overrides win.
    """
    effective_now = now or timezone.now()
    by_key: dict[tuple[str, str], ResolvedToolPrice] = {
        (card.app_id, ""): _from_verified_card(card)
        for card in VERIFIED_MANAGED_TOOL_CARDS
    }
    try:
        for row in ManagedToolPriceRate.objects.filter(is_active=True).order_by(
            "app_id", "tool_name"
        ):
            if is_rate_row_expired(row, effective_now):
                logger.warning(
                    "managed_tool_rate_expired",
                    app_id=row.app_id,
                    tool_name=row.tool_name,
                    effective_until=(
                        row.price_effective_until.isoformat()
                        if row.price_effective_until
                        else None
                    ),
                )
                continue
            source = "db_tool_override" if row.tool_name else "db_default"
            by_key[(row.app_id, row.tool_name)] = _from_row(row, source)
    except DatabaseError:
        logger.exception("managed_tool_rate_feed_db_fallback")

    cards = [by_key[key].to_gateway_price_card() for key in sorted(by_key.keys())]
    return {
        "schema": "tool-price-card-v1",
        "generated_at": effective_now.isoformat(),
        "count": len(cards),
        "cards": cards,
    }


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


def load_rates_from_json_source(source: str) -> list[ToolRateEntry]:
    """Load managed tool rate entries from a local JSON file or validated HTTP(S) URL."""
    trimmed = source.strip()
    if trimmed.startswith(("http://", "https://")):
        _assert_safe_feed_url(trimmed)
        opener = build_opener(_NoRedirectHandler)
        req = Request(
            trimmed,
            headers={
                "Accept": "application/json",
                "User-Agent": "futureagi-pricing-sync/1",
            },
        )
        with opener.open(req, timeout=_FEED_TIMEOUT_SECONDS) as resp:
            raw_bytes = resp.read(_MAX_FEED_BYTES + 1)
        if len(raw_bytes) > _MAX_FEED_BYTES:
            raise ValueError(f"Pricing feed exceeds {_MAX_FEED_BYTES} byte limit.")
        payload = json.loads(raw_bytes.decode("utf-8"))
    else:
        payload = json.loads(Path(trimmed).read_text(encoding="utf-8"))

    if isinstance(payload, dict) and isinstance(payload.get("rates"), list):
        items = payload["rates"]
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError("Pricing JSON must be a list or an object with a rates list.")

    out: list[ToolRateEntry] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("Each pricing feed entry must be a JSON object.")
        out.append(dict(item))  # type: ignore[arg-type]
    return out


def seed_default_managed_tool_rates(*, force: bool = False) -> SyncRatesSummary:
    """Seed all 26 verified Instant-Managed connector default rates at 0% pass-through."""
    entries: list[ToolRateEntry] = [
        {
            "app_id": card.app_id,
            "tool_name": "",
            "unit": card.unit,
            "upstream_usd_per_unit": micros_to_usd(card.upstream_micros_per_unit),
            "markup_bps": card.markup_bps,
            "free_on_failure": card.free_on_failure,
            "vendor_pricing_url": card.source_url,
            "last_verified_at": card.last_verified_at,
        }
        for card in VERIFIED_MANAGED_TOOL_CARDS
    ]
    return sync_managed_tool_rates(entries, force=force)
