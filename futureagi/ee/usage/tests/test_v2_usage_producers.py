"""Ledger route gating, lifetime counter keys across month rollover, and the legacy PAYG plan hint."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps
from django.test import override_settings
from django.urls import Resolver404, URLResolver, clear_url_caches
from django.urls.resolvers import RegexPattern

import ee.usage.urls as usage_urls
from ee.usage.services import metering, usage_ingest
from ee.usage.services.metering import (
    LIFETIME_PERIOD,
    is_v2_first_plan_hint,
    lifetime_usage_key,
    monthly_usage_key,
    resolve_usage_key,
)
from ee.usage.tests.ledger_support import CATALOG_DIR, v1_event, with_catalog


def test_ledger_v1_routes_hidden_without_catalog_and_exposed_with_catalog(tmp_path):
    real_is_installed = apps.is_installed

    def _no_cloud(app_name: str) -> bool:
        if app_name == "ee.cloud.control_plane":
            return False
        return real_is_installed(app_name)

    try:
        with (
            patch.object(apps, "is_installed", side_effect=_no_cloud),
            override_settings(BILLING_PRICE_CATALOG_DIR=str(tmp_path)),
        ):
            mod = importlib.reload(usage_urls)
            resolver = URLResolver(RegexPattern(r"^/"), mod.urlpatterns)
            for route in ("/ledger/v1/events/", "/ledger/v1/balance/"):
                try:
                    resolver.resolve(route)
                except Resolver404:
                    pass
                else:
                    raise AssertionError(
                        f"{route} should be hidden when no catalog exists"
                    )

        with (
            patch.object(apps, "is_installed", side_effect=_no_cloud),
            override_settings(BILLING_PRICE_CATALOG_DIR=str(CATALOG_DIR)),
        ):
            mod = importlib.reload(usage_urls)
            resolver = URLResolver(RegexPattern(r"^/"), mod.urlpatterns)
            assert resolver.resolve("/ledger/v1/events/").url_name == "ledger-v1-events"
            assert (
                resolver.resolve("/ledger/v1/balance/").url_name == "ledger-v1-balance"
            )
    finally:
        importlib.reload(usage_urls)
        clear_url_caches()


def test_lifetime_usage_key_does_not_rotate_by_month_and_legacy_payg_not_v2_first():
    k = lifetime_usage_key("org-dev", "gateway_requests")
    assert k == "usage:org-dev:gateway_requests:lifetime"
    assert "2026-" not in k

    assert is_v2_first_plan_hint("payg") is False
    assert is_v2_first_plan_hint("legacy_payg") is False
    assert is_v2_first_plan_hint("free") is False
    assert is_v2_first_plan_hint("developer") is True
    assert is_v2_first_plan_hint("team") is True
    assert is_v2_first_plan_hint("business") is True


class _MemoryRedis:
    """Minimal in-memory Redis double for period-key parity tests."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.data: dict[str, str] = dict(initial or {})

    def get(self, name: str) -> str | None:
        return self.data.get(name)


def test_resolve_usage_key_matches_monthly_and_lifetime_parity():
    period = "2026-12"
    monthly = monthly_usage_key("org-dev", "tracing_events", period)
    lifetime = lifetime_usage_key("org-dev", "tracing_events")
    assert monthly == "usage:org-dev:tracing_events:2026-12"
    assert lifetime == "usage:org-dev:tracing_events:lifetime"

    # Without a lifetime key, resolve_usage_key reads the monthly key (matching fi-collector).
    empty_redis = _MemoryRedis({monthly: "1200"})
    assert (
        resolve_usage_key(
            "org-dev",
            "tracing_events",
            period=period,
            redis_client=empty_redis,
        )
        == monthly
    )

    # Explicit period="lifetime" or a present lifetime key selects the lifetime key.
    assert (
        resolve_usage_key(
            "org-dev",
            "tracing_events",
            period=LIFETIME_PERIOD,
            redis_client=empty_redis,
        )
        == lifetime
    )
    both_redis = _MemoryRedis({monthly: "1200", lifetime: "2500"})
    assert (
        resolve_usage_key(
            "org-dev",
            "tracing_events",
            period=period,
            redis_client=both_redis,
        )
        == lifetime
    )


def test_check_usage_developer_enforces_monthly_key_without_double_counting(
    monkeypatch,
):
    period = "2026-12"
    monthly = monthly_usage_key("org-dev", "tracing_events", period)
    lifetime = lifetime_usage_key("org-dev", "tracing_events")
    redis_store = _MemoryRedis({monthly: "49999"})

    fake_cfg = SimpleNamespace(
        get_call_type=lambda ev: SimpleNamespace(
            dimension="tracing_events", per_call=1
        ),
        get_plan=lambda p: SimpleNamespace(usage_caps="hard"),
        get_dimension=lambda d: SimpleNamespace(
            display_name="Tracing Events",
            native_unit="events",
            native_to_display_divisor=Decimal(1),
        ),
        get_free_allowance=lambda d, p: Decimal(50000),
    )

    def _fake_eval(usage_key: str, limit: float, amount: float) -> float:
        current = float(redis_store.get(usage_key) or 0)
        return -1.0 if (current + amount) > limit else current

    monkeypatch.setattr(
        metering.BillingConfig, "get", classmethod(lambda cls: fake_cfg)
    )
    monkeypatch.setattr(metering, "get_redis", lambda: redis_store)
    monkeypatch.setattr(metering, "_get_cached_billing_status", lambda org_id: "active")
    monkeypatch.setattr(metering, "_get_cached_plan", lambda org_id: "developer")
    monkeypatch.setattr(metering, "_get_current_period", lambda: period)
    monkeypatch.setattr(
        metering, "_check_cloud_v2_usage_admission", lambda *a, **k: None
    )
    monkeypatch.setattr(metering, "_eval_check_quota", _fake_eval)
    monkeypatch.setattr(
        "ee.usage.services.balance_cache.admission_refusal",
        lambda org_id, event_type: None,
    )

    # Developer org with only monthly counter present enforces the monthly cap
    # and never mutates Redis during pre-check.
    ok = metering.check_usage("org-dev", "tracing_event", amount=1)
    assert ok.allowed is True
    denied = metering.check_usage("org-dev", "tracing_event", amount=2)
    assert denied.allowed is False
    assert denied.error_code == "FREE_TIER_LIMIT"
    assert denied.current_usage == 49999.0
    assert redis_store.data == {monthly: "49999"}

    # When both monthly and lifetime keys hold 25,000, pre-check reads lifetime
    # once (25,000, not 50,000) so a request is never double-counted across keys.
    redis_store.data[monthly] = "25000"
    redis_store.data[lifetime] = "25000"
    allowed_once = metering.check_usage("org-dev", "tracing_event", amount=25000)
    assert allowed_once.allowed is True


@pytest.mark.django_db
def test_usage_ingest_counts_one_request_once_per_period(organization):
    from ee.usage.models.billing_ledger import UsageEventRecord
    from ee.usage.models.usage import UsageEventLog

    received_at = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    event = v1_event(
        organization.pk,
        f"fa:usage:v1:evals:{organization.pk}:error_localizer:period-once:1",
        dimension="ai_credits",
        event_type="error_localizer",
        product="evals",
        unit="credits",
        quantity="5",
        occurred_at="2026-11-30T11:30:00Z",
    )

    with with_catalog():
        (first,) = usage_ingest.ingest_events(
            [event],
            in_process_system="fa_platform",
            received_at=received_at,
        )
        (duplicate,) = usage_ingest.ingest_events(
            [dict(event)],
            in_process_system="fa_platform",
            received_at=received_at,
        )

    assert first.status == "accepted"
    assert duplicate.status == "duplicate"
    logs = list(UsageEventLog.objects.filter(event_id=event["event_id"]))
    records = list(UsageEventRecord.objects.filter(event_uuid=event["event_id"]))
    assert len(logs) == 1
    assert len(records) == 1
    assert logs[0].period == "2026-11"
    assert records[0].period == "2026-11"
    assert logs[0].amount_raw == Decimal("5")
