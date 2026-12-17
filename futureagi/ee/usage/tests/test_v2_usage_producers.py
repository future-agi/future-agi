"""Ledger route gating, lifetime counter keys across month rollover, and the legacy PAYG plan hint."""

from __future__ import annotations

import importlib
from unittest.mock import patch

from django.apps import apps
from django.test import override_settings
from django.urls import Resolver404, URLResolver, clear_url_caches
from django.urls.resolvers import RegexPattern

import ee.usage.urls as usage_urls
from ee.usage.services.metering import is_v2_first_plan_hint, lifetime_usage_key
from ee.usage.tests.ledger_support import CATALOG_DIR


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
