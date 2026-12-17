"""Tests for OME-1586 (memory-storage & BYOK deterministic producers),
OME-1595 (lifetime counter key across month rollover), and OME-2292 (legacy PAYG plan hint)."""

from __future__ import annotations

from unittest.mock import patch

from ee.usage.services.metering import is_v2_first_plan_hint, lifetime_usage_key
from ee.usage.services.v2_producers import (
    emit_gateway_byok_request,
    emit_memory_storage_gib_hours,
)


def test_memory_storage_and_byok_producers_emit_deterministic_event_ids():
    emitted = []
    with patch("ee.usage.services.v2_producers.emit", side_effect=emitted.append):
        e1 = emit_memory_storage_gib_hours(
            org_id="org-1", gib_hours=12.5, window_id="2026-12-13T18"
        )
        e2 = emit_memory_storage_gib_hours(
            org_id="org-1", gib_hours=12.5, window_id="2026-12-13T18"
        )
        b1 = emit_gateway_byok_request(
            org_id="org-1", request_id="req-42", provider="openai", model="gpt-4o-mini"
        )
        b2 = emit_gateway_byok_request(
            org_id="org-1", request_id="req-42", provider="openai", model="gpt-4o-mini"
        )

    assert e1 is not None and e2 is not None
    assert e1.event_type == "memory_storage_gib_hours"
    assert e1.event_id == e2.event_id
    assert b1 is not None and b2 is not None
    assert b1.event_type == "gateway_byok_requests"
    assert b1.event_id == b2.event_id
    assert len(emitted) == 4


def test_lifetime_usage_key_does_not_rotate_by_month_and_legacy_payg_not_v2_first():
    k = lifetime_usage_key("org-dev", "gateway_requests")
    assert k == "usage:org-dev:gateway_requests:lifetime"
    assert "2026-" not in k

    # OME-2292: legacy payg must NEVER be guessed as V2-first
    assert is_v2_first_plan_hint("payg") is False
    assert is_v2_first_plan_hint("legacy_payg") is False
    assert is_v2_first_plan_hint("free") is False
    assert is_v2_first_plan_hint("developer") is True
    assert is_v2_first_plan_hint("team") is True
    assert is_v2_first_plan_hint("business") is True
