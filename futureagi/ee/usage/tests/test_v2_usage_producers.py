"""Lifetime counter key across month rollover, and the legacy PAYG plan hint."""

from __future__ import annotations

from ee.usage.services.metering import is_v2_first_plan_hint, lifetime_usage_key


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
