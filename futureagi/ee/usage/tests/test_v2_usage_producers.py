"""Tests for Pricing V2 usage producers, ledger route gating, lifetime counter keys, and legacy PAYG hints."""

from __future__ import annotations

import importlib
from unittest.mock import patch

from django.apps import apps
from django.test import override_settings
from django.urls import Resolver404, URLResolver, clear_url_caches
from django.urls.resolvers import RegexPattern

import ee.usage.services.v2_producers as v2_producers
import ee.usage.urls as usage_urls
from ee.usage.schemas.event_types import V2BillingEventType
from ee.usage.services.metering import is_v2_first_plan_hint, lifetime_usage_key
from ee.usage.services.v2_producers import emit_memory_storage_gb_month
from ee.usage.tests.ledger_support import CATALOG_DIR


def test_memory_storage_producer_uses_canonical_gb_month_event_type_and_byok_removed():
    emitted = []
    with patch("ee.usage.services.v2_producers.emit", side_effect=emitted.append):
        e1 = emit_memory_storage_gb_month(
            org_id="org-1", gb_months=0.5, window_id="2026-12-13T18"
        )
        e2 = emit_memory_storage_gb_month(
            org_id="org-1", gb_months=0.5, window_id="2026-12-13T18"
        )

    assert e1 is not None and e2 is not None
    assert (
        e1.event_type
        == V2BillingEventType.MEMORY_STORAGE_GB_MONTH.value
        == "memory_storage_gb_month"
    )
    assert e1.properties["unit"] == "gb_months"
    assert e1.event_id == e2.event_id
    assert len(emitted) == 2
    assert not hasattr(v2_producers, "emit_gateway_byok_request")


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
