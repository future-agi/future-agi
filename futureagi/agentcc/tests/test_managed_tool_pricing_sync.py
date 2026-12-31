"""Tests for OME-1596: 26-vendor verified managed-tool pricing, 0% markup,
Temporal schedule registration, and Go-vs-Django micro-exact parity."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agentcc.services.managed_tool_pricing import (
    BYO_EXECUTION_FEE_MICROS,
    DEFAULT_MANAGED_TOOL_MARKUP_BPS,
    MANAGED_EXECUTION_FEE_MICROS,
    VERIFIED_MANAGED_TOOL_CARDS,
    get_managed_tool_price_card,
    get_managed_tool_price_cards_payload,
    rate_managed_tool_call,
    sync_managed_tool_price_cards,
)
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.managed_tool_pricing import (
    MANAGED_TOOL_PRICING_SCHEDULES,
    sync_managed_tool_price_cards_activity,
)


def test_all_26_managed_tool_cards_verified_and_zero_markup():
    assert DEFAULT_MANAGED_TOOL_MARKUP_BPS == 0
    assert len(VERIFIED_MANAGED_TOOL_CARDS) == 34
    for card in VERIFIED_MANAGED_TOOL_CARDS:
        assert card.markup_bps == 0
        assert re.fullmatch(r"2026-12-(?:1[1-4]|30)", card.last_verified_at)
        assert card.source_url.startswith("https://")
        assert card.billed_micros_per_unit == card.upstream_micros_per_unit

    for wave2_app in (
        "google-gemini",
        "google-maps",
        "elevenlabs",
        "cohere",
    ):
        assert get_managed_tool_price_card(wave2_app) is not None
    for free_app in (
        "sec-edgar",
        "arxiv-papers-mcp",
        "noaa-weather-mcp",
        "frankfurter-fx",
        "wikipedia",
        "nws-weather",
    ):
        card = get_managed_tool_price_card(free_app)
        assert card is not None
        assert card.upstream_micros_per_unit == 0
        assert card.billed_micros_per_unit == 0


def test_go_gateway_price_table_matches_django_catalog_to_the_micro():
    repo_root = Path(__file__).resolve().parents[3]
    go_path = repo_root / "agentcc-gateway" / "internal" / "mcp" / "price_table.go"
    assert go_path.is_file()
    go_src = go_path.read_text()

    go_cards = {}
    for m in re.finditer(
        r'mk\("([^"]+)",\s*"([^"]+)",\s*([0-9.]+),\s*"([^"]+)",\s*"(https://[^"]+)"\)',
        go_src,
    ):
        app_id, unit, usd_str, verified_at, url = m.groups()
        go_cards[app_id] = (unit, round(float(usd_str) * 1_000_000), verified_at, url)

    assert len(go_cards) == 34
    for card in VERIFIED_MANAGED_TOOL_CARDS:
        assert card.app_id in go_cards
        go_unit, go_micros, go_verified_at, go_url = go_cards[card.app_id]
        assert go_unit == card.unit
        assert go_micros == card.billed_micros_per_unit
        assert go_verified_at == card.last_verified_at
        assert go_url == card.source_url


def test_byo_and_managed_execution_fees_and_exa_zero_markup_rating():
    byo_free = rate_managed_tool_call(
        "custom-byo", is_managed=False, vendor_units=0, free_allowance_exhausted=False
    )
    assert byo_free == {
        "dimension": "mcp_byo_calls",
        "units": 1,
        "execution_fee_micros": 0,
        "upstream_cost_micros": 0,
        "total_billed_micros": 0,
    }
    byo_paid = rate_managed_tool_call(
        "custom-byo", is_managed=False, vendor_units=0, free_allowance_exhausted=True
    )
    assert byo_paid["execution_fee_micros"] == BYO_EXECUTION_FEE_MICROS == 240
    assert byo_paid["total_billed_micros"] == 240

    exa_paid = rate_managed_tool_call(
        "exa", is_managed=True, vendor_units=1, free_allowance_exhausted=True
    )
    assert exa_paid["dimension"] == "mcp_managed_calls"
    assert exa_paid["execution_fee_micros"] == MANAGED_EXECUTION_FEE_MICROS == 1500
    assert exa_paid["upstream_cost_micros"] == 4000
    assert exa_paid["total_billed_micros"] == 5500


# The activity wrapper closes stale DB connections first, so it needs DB access
# whenever an earlier test on the same worker left a connection open.
@pytest.mark.django_db
def test_managed_tool_pricing_schedule_and_sync_activity():
    schedule_ids = {s.schedule_id for s in ALL_SCHEDULES}
    assert "agentcc-managed-tool-pricing-sync" in schedule_ids
    assert len(MANAGED_TOOL_PRICING_SCHEDULES) == 1

    res = sync_managed_tool_price_cards()
    assert res["status"] == "synced"
    assert res["card_count"] == 34
    assert res["default_markup_bps"] == 0
    payload = get_managed_tool_price_cards_payload()
    assert payload["schema"] == "tool-price-card-v1"
    assert payload["count"] == 34
    assert len(payload["cards"]) == 34
    for card in payload["cards"]:
        assert "usd_per_unit" in card
        assert "vendor_pricing_url" in card
        assert card["vendor_pricing_url"].startswith("https://")
    activity_res = sync_managed_tool_price_cards_activity()
    assert activity_res["card_count"] == 34


def test_internal_price_cards_view_accepts_mcp_internal_header_and_fails_closed(
    monkeypatch,
):
    from rest_framework.test import APIClient

    client = APIClient()
    url = "/agentcc/internal/mcp/tool-price-cards/"

    # Fail closed when secret is unset
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_SECRET", raising=False)
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    resp = client.get(url, HTTP_X_AGENTCC_MCP_INTERNAL="any-secret")
    assert resp.status_code in (401, 403)

    # Configured secret: wrong header refused, exact Go header succeeds with aligned feed
    secret = "mcp-django-shared-secret-32-bytes-minimum-ok"
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", secret)

    refused = client.get(url, HTTP_X_AGENTCC_MCP_INTERNAL="wrong-secret")
    assert refused.status_code in (401, 403)

    ok = client.get(url, HTTP_X_AGENTCC_MCP_INTERNAL=secret)
    assert ok.status_code == 200
    body = ok.json()
    assert body["schema"] == "tool-price-card-v1"
    assert body["count"] == 34
    assert body["default_markup_bps"] == 0
    exa = next(c for c in body["cards"] if c["app_id"] == "exa")
    assert exa["usd_per_unit"] == 0.004
    assert exa["upstream_micros_per_unit"] == 4000
    assert exa["billed_micros_per_unit"] == 4000
    assert exa["markup_bps"] == 0
    assert exa["vendor_pricing_url"] == "https://exa.ai/pricing"

    # Cross-service Exa verification: feed card settles 4000 micros at 0 bps + managed execution fee
    rated = rate_managed_tool_call(
        exa["app_id"], is_managed=True, vendor_units=1, free_allowance_exhausted=True
    )
    assert rated["dimension"] == "mcp_managed_calls"
    assert rated["upstream_cost_micros"] == exa["billed_micros_per_unit"] == 4000
    assert rated["execution_fee_micros"] == MANAGED_EXECUTION_FEE_MICROS == 1500
    assert rated["total_billed_micros"] == 5500


def test_every_mapped_active_managed_app_has_django_and_go_price_card():
    """Invariant: every catalog app with both a standard env mapping and an
    active managed provider must carry a verified price card so live calls
    never fail with managed_price_missing."""
    import gzip
    import json

    from agentcc.services.connector_catalog_parts import bundle_path
    from agentcc.services.managed_connector_catalog import STANDARD_VENDOR_KEY_ENV_MAP

    bundle = json.load(gzip.open(bundle_path()))
    active_apps = {
        a["id"]
        for a in bundle.get("apps", [])
        if (a.get("lifecycle") or {}).get("status") == "active"
    }
    active_managed = {
        p["app"]
        for p in bundle.get("providers", [])
        if p.get("id") == "managed"
        and p.get("app") in active_apps
        and (p.get("lifecycle") or {}).get("status") == "active"
    }
    priced = {c.app_id for c in VERIFIED_MANAGED_TOOL_CARDS}
    mapped_active = set(STANDARD_VENDOR_KEY_ENV_MAP) & active_managed
    missing = sorted(mapped_active - priced)
    assert missing == [], f"Mapped active managed apps missing price cards: {missing}"


def test_no_new_priced_managed_app_uses_unreviewed_upstream_mcp():
    """Security invariant: every newly priced active managed connector (outside
    the pre-existing grandfathered base set) must use an explicit audited tool
    list (kind=rest operations or non-empty tools.items allowlist), never an
    opaque upstream_mcp surface on a shared vendor key."""
    import gzip
    import json

    from agentcc.services.connector_catalog_parts import bundle_path

    grandfathered_base = frozenset(
        {
            "parallel-search",
            "parallel-task",
            "exa",
            "firecrawl",
            "perplexity",
            "tavily",
            "brave-search",
            "jina-ai",
            "serper",
            "serpapi",
            "apify",
            "browserbase",
            "scrapegraphai",
            "spider-cloud",
            "wolfram-alpha",
            "openweather",
            "sec-edgar",
            "kagi",
            "you-com",
            "diffbot",
            "scrapingbee",
            "zenrows",
            "linkup",
            "valyu",
            "arxiv-papers-mcp",
            "noaa-weather-mcp",
        }
    )
    bundle = json.load(gzip.open(bundle_path()))
    active_apps = {
        a["id"]
        for a in bundle.get("apps", [])
        if (a.get("lifecycle") or {}).get("status") == "active"
    }
    priced = {c.app_id for c in VERIFIED_MANAGED_TOOL_CARDS}
    violations = []
    for p in bundle.get("providers", []):
        app_id = p.get("app")
        if (
            p.get("id") != "managed"
            or app_id not in active_apps
            or app_id not in priced
            or app_id in grandfathered_base
            or (p.get("lifecycle") or {}).get("status") != "active"
        ):
            continue
        tools = p.get("tools") or {}
        if tools.get("source") == "upstream_mcp" and not tools.get("items"):
            violations.append(app_id)
    assert violations == [], (
        f"Newly priced managed apps must not expose unreviewed upstream_mcp: {violations}"
    )
