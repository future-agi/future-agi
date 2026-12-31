"""A free organization from before Pricing V2 keeps its monthly allowances, in
check_usage and in the limits published for the gateway and the trace collector."""

from __future__ import annotations

import sys
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ee.usage.schemas.billing_config import (
    ApiCallTypeConfig,
    BillingConfigSchema,
    DimensionConfig,
    PlanConfig,
)
from ee.usage.services import metering
from ee.usage.services.config import BillingConfig

pytestmark = pytest.mark.unit

GIB = 1024**3
KEPT = {
    "storage": Decimal("50"),
    "ai_credits": Decimal("2000"),
    "gateway_requests": Decimal("100000"),
    "voice_sim_minutes": Decimal("60"),
}


def _dimension(unit: str, divisor: int = 1) -> DimensionConfig:
    return DimensionConfig(
        display_name=unit,
        native_unit=unit,
        display_unit="GB" if divisor > 1 else unit,
        native_to_display_divisor=divisor,
        aggregation="sum",
    )


def _plan(caps: str) -> PlanConfig:
    return PlanConfig(display_name=caps, platform_fee=Decimal("0"), usage_caps=caps)


CONFIG = BillingConfig(
    BillingConfigSchema(
        plans={"free": _plan("hard"), "payg": _plan("soft")},
        dimensions={
            "storage": _dimension("bytes", GIB),
            "ai_credits": _dimension("credits"),
            "gateway_requests": _dimension("requests"),
            "voice_sim_minutes": _dimension("minutes"),
        },
        pricing_tiers={},
        entitlements={
            "free_storage_gb": {"free": 1, "payg": 50},
            "free_ai_credits": {"free": 0, "payg": 2000},
            "free_gateway_requests": {"free": -1, "payg": 100000},
            "free_voice_sim_minutes": {"free": 0, "payg": 60},
        },
        api_call_types={
            "falcon_ai_chat": ApiCallTypeConfig(dimension="ai_credits", per_call=1),
            "voice_call": ApiCallTypeConfig(
                dimension="voice_sim_minutes", amount_from="duration_minutes"
            ),
        },
        ee_bands={},
        ai_credit_models={},
    )
)


@pytest.fixture
def cloud(monkeypatch):
    """Cloud with ``org-existing`` from before Pricing V2, ``org-contract`` under
    a contract, and every other organization new and without credit."""
    state = SimpleNamespace(
        counters={}, checked=[], published={}, status="active", admission=MagicMock()
    )
    state.admission.return_value = {"allowed": False, "error_code": "NO_CREDITS"}

    for name in ("ee.cloud", "ee.cloud.billing"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    modules = {
        "entitlements_v2": {
            "check_v2_usage_admission": state.admission,
            "existing_free_allowances": lambda org_id: (
                dict(KEPT) if org_id == "org-existing" else {}
            ),
        },
        "pricing_v2": {
            "V2_RETIRED_LEGACY_DIMENSIONS": frozenset({"voice_sim_minutes"}),
            "V2_INFORMATIONAL_DIMENSIONS": frozenset(
                {"gateway_requests", "voice_sim_minutes"}
            ),
        },
    }
    for name, attrs in modules.items():
        module = ModuleType(f"ee.cloud.billing.{name}")
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        monkeypatch.setattr(
            sys.modules["ee.cloud.billing"], name, module, raising=False
        )

    fake_redis = MagicMock()
    fake_redis.get.side_effect = state.counters.get

    def quota_script(usage_key: str, limit: float, amount: float) -> float:
        state.checked.append(usage_key)
        used = float(state.counters.get(usage_key) or 0)
        return -1 if limit >= 0 and used + amount > limit else used

    monkeypatch.setattr(metering.BillingConfig, "get", lambda: CONFIG)
    monkeypatch.setattr(metering, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(metering, "get_cached_plan", lambda _org: "free")
    monkeypatch.setattr(
        metering, "_get_cached_billing_status", lambda _org: state.status
    )
    monkeypatch.setattr(
        metering, "_pays_by_contract", lambda org_id: org_id == "org-contract"
    )
    monkeypatch.setattr(metering, "_eval_check_quota", quota_script)
    monkeypatch.setattr(
        metering,
        "publish_quota",
        lambda _org, dim, limit: state.published.__setitem__(dim, limit),
    )
    monkeypatch.setattr(
        "ee.usage.services.balance_cache.admission_refusal", lambda *_a: None
    )
    return state


def test_ai_use_needs_no_credit_and_stops_at_the_monthly_allowance(cloud):
    month_key = metering.monthly_usage_key("org-existing", "ai_credits")
    cloud.counters[metering.lifetime_usage_key("org-existing", "ai_credits")] = "900000"
    cloud.counters[month_key] = "1999"
    assert metering.check_usage("org-existing", "falcon_ai_chat").allowed is True

    cloud.counters[month_key] = "2000"
    refused = metering.check_usage("org-existing", "falcon_ai_chat")
    assert refused.allowed is False
    assert refused.error_code == "FREE_TIER_LIMIT"
    assert refused.limit == 2000.0
    assert refused.upgrade_cta is not None
    assert refused.upgrade_cta.plan == "team"

    assert cloud.checked == [month_key, month_key]
    cloud.admission.assert_not_called()


def test_voice_simulation_is_limited_in_minutes(cloud):
    month_key = metering.monthly_usage_key("org-existing", "voice_sim_minutes")
    cloud.counters[month_key] = "59"
    assert metering.check_usage("org-existing", "voice_call", amount=1).allowed
    refused = metering.check_usage("org-existing", "voice_call", amount=2)
    assert refused.allowed is False
    assert refused.dimension == "voice_sim_minutes"
    cloud.admission.assert_not_called()


def test_a_new_free_org_follows_pricing_v2(cloud):
    refused = metering.check_usage("org-new", "falcon_ai_chat")
    assert refused.allowed is False
    assert refused.error_code == "NO_CREDITS"
    cloud.admission.assert_called_once()
    assert cloud.checked == []


def test_published_limits_of_an_existing_free_org(cloud):
    kept = {
        "storage": 50.0 * GIB,
        "ai_credits": 2000.0,
        "gateway_requests": -1.0,
        "voice_sim_minutes": 60.0,
    }
    metering.publish_quotas_for_org("org-existing")
    assert cloud.published == kept

    # Nothing is included while an invoice is unpaid: the earlier limit is back.
    cloud.status = "unpaid"
    metering.publish_quotas_for_org("org-existing")
    assert cloud.published == {**kept, "gateway_requests": 100000.0}


def test_published_limits_of_a_new_free_org(cloud):
    metering.publish_quotas_for_org("org-new")
    assert cloud.published == {
        "storage": 1.0 * GIB,
        "ai_credits": 0.0,
        "gateway_requests": -1.0,
        "voice_sim_minutes": -1.0,
    }


@pytest.mark.parametrize(
    ("org_id", "plan"),
    [
        ("org-existing", "payg"),
        # A contract leaves the stored plan alone, and sets the limits itself.
        ("org-contract", "free"),
    ],
)
def test_a_paid_plan_and_a_contract_have_no_free_limit(cloud, org_id, plan):
    metering.publish_quotas_for_org(org_id, plan=plan)
    assert cloud.published == dict.fromkeys(KEPT, -1.0)


def test_a_cloud_release_that_names_no_allowances(cloud):
    del sys.modules["ee.cloud.billing.entitlements_v2"].existing_free_allowances
    assert metering.check_usage("org-existing", "falcon_ai_chat").error_code == (
        "NO_CREDITS"
    )
    metering.publish_quotas_for_org("org-existing")
    assert cloud.published["storage"] == 1.0 * GIB
