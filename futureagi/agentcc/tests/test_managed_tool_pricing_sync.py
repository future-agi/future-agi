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
    assert len(VERIFIED_MANAGED_TOOL_CARDS) == 26
    for card in VERIFIED_MANAGED_TOOL_CARDS:
        assert card.markup_bps == 0
        assert re.fullmatch(r"2026-12-(?:1[1-4])", card.last_verified_at)
        assert card.source_url.startswith("https://")
        assert card.billed_micros_per_unit == card.upstream_micros_per_unit

    for free_app in ("sec-edgar", "arxiv-papers-mcp", "noaa-weather-mcp"):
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

    assert len(go_cards) == 26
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

    stored = {}

    class _FakeCache:
        def set(self, k, v, timeout=None):
            stored[k] = (v, timeout)

    res = sync_managed_tool_price_cards(cache_backend=_FakeCache())
    assert res["status"] == "synced"
    assert res["card_count"] == 26
    assert res["default_markup_bps"] == 0
    assert "agentcc:managed_tool_price_cards:v1" in stored
    payload = get_managed_tool_price_cards_payload()
    assert len(payload["cards"]) == 26
    activity_res = sync_managed_tool_price_cards_activity()
    assert activity_res["card_count"] == 26
