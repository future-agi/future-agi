"""OME-1596 unit tests: zero non-custom markup migration, vendor verification dates, and scheduled sync."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agentcc.services import managed_tool_pricing as mtp


def test_all_26_fallback_rates_have_zero_markup_url_and_verification_date():
    assert len(mtp.DEFAULT_MANAGED_TOOL_RATES) == 26
    for app_id, spec in mtp.DEFAULT_MANAGED_TOOL_RATES.items():
        rate = mtp._from_default(app_id, spec)
        assert rate.markup_bps == 0
        assert rate.billed_micros_per_unit == rate.upstream_micros_per_unit
        assert rate.vendor_pricing_url.startswith("https://")
        assert rate.last_verified_at == mtp.DEFAULT_VENDOR_PRICE_VERIFIED_AT
        card = rate.to_gateway_price_card()
        assert card["markup_bps"] == 0
        assert card["last_verified_at"] == mtp.DEFAULT_VENDOR_PRICE_VERIFIED_AT.isoformat()


def test_from_row_enforces_zero_markup_on_non_custom_and_preserves_custom_override():
    legacy_non_custom = SimpleNamespace(
        app_id="exa",
        tool_name="",
        unit="search",
        upstream_usd_per_unit=Decimal("0.005000"),
        markup_bps=2000,
        is_custom_override=False,
        free_on_failure=True,
        max_usd_per_call=Decimal("0.100000"),
        vendor_pricing_url="https://exa.ai/pricing",
        last_verified_at=datetime(2026, 12, 10, tzinfo=UTC),
        price_effective_until=None,
    )
    resolved_default = mtp._from_row(legacy_non_custom, "db_default")
    assert resolved_default.markup_bps == 0
    assert resolved_default.billed_micros_per_unit == 5_000

    deliberate_override = SimpleNamespace(
        **{**legacy_non_custom.__dict__, "is_custom_override": True}
    )
    resolved_override = mtp._from_row(deliberate_override, "db_default")
    assert resolved_override.markup_bps == 2000
    assert resolved_override.billed_micros_per_unit == 6_000


def test_migration_0116_zeros_only_non_custom_rows():
    mod = importlib.import_module(
        "agentcc.migrations.0116_zero_non_custom_managed_tool_markup"
    )
    fake_qs = MagicMock()
    fake_model = MagicMock()
    fake_model.objects.filter.return_value = fake_qs
    fake_qs.exclude.return_value = fake_qs
    fake_apps = MagicMock()
    fake_apps.get_model.return_value = fake_model

    mod.zero_non_custom_markup(fake_apps, None)

    fake_apps.get_model.assert_called_once_with("prism", "ManagedToolPriceRate")
    fake_model.objects.filter.assert_called_once_with(is_custom_override=False)
    fake_qs.exclude.assert_called_once_with(markup_bps=0)
    fake_qs.update.assert_called_once_with(markup_bps=0)


def test_sync_does_not_fabricate_verification_date_when_source_omits_it():
    saved_objs = []

    class _FakeQS:
        def filter(self, **kw):
            return self

        def first(self):
            return None

        def order_by(self, *args):
            return []

    class _FakeMgr:
        def select_for_update(self):
            return _FakeQS()

        def filter(self, **kw):
            return _FakeQS()

    def _capture_save(self, *args, **kwargs):
        saved_objs.append(self)

    with (
        patch.object(mtp.ManagedToolPriceRate, "objects", _FakeMgr()),
        patch.object(mtp.ManagedToolPriceRate, "full_clean"),
        patch.object(mtp.ManagedToolPriceRate, "save", _capture_save),
        patch("django.db.transaction.Atomic.__enter__", return_value=None),
        patch("django.db.transaction.Atomic.__exit__", return_value=None),
    ):
        mtp.sync_managed_tool_rates(
            [
                {
                    "app_id": "exa",
                    "unit": "search",
                    "upstream_usd_per_unit": "0.005000",
                    "vendor_pricing_url": "https://exa.ai/pricing",
                }
            ]
        )

    assert len(saved_objs) == 1
    assert saved_objs[0].last_verified_at is None
    assert saved_objs[0].markup_bps == 0


def test_managed_tool_pricing_sync_schedule_is_registered():
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tfc.temporal.schedules import (
        AGENTCC_MANAGED_TOOL_PRICING_SCHEDULES,
        ALL_SCHEDULES,
    )

    (schedule,) = AGENTCC_MANAGED_TOOL_PRICING_SCHEDULES
    assert schedule.schedule_id == "agentcc-managed-tool-pricing-sync"
    assert schedule.interval_seconds == 86400
    assert schedule in ALL_SCHEDULES
    assert schedule.activity_name in _ACTIVITY_REGISTRY
