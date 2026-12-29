"""Epoch monthly spend cap on Cloud: both entitlement keys hold $1.00 credits.

ee's billing.yaml states the same dollar caps under epoch_monthly_spend_usd and
epoch_monthly_spend_credits (Developer 15, Scale 2500, -1 unlimited). An org's
own row on either key beats every plan default, and at the same level the
newer key wins. Nothing is divided by 100.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from redis.exceptions import RedisError

from accounts.models import Organization
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanChoices,
    PlanEntitlement,
    SubscriptionTier,
)
from ee.usage.services.config import BillingConfig
from simulate.services import harness_usage

pytestmark = pytest.mark.django_db

USD = "epoch_monthly_spend_usd"
OLD = "epoch_monthly_spend_credits"


@pytest.fixture
def cloud(monkeypatch, settings):
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 777
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch("ee.usage.services.entitlements._cache_get", return_value=None),
        patch("ee.usage.services.entitlements._cache_setex"),
        patch("ee.usage.services.metering.get_request_redis", side_effect=RedisError),
        patch.object(BillingConfig, "get", return_value=BillingConfig._empty()),
    ):
        yield


def _org(plan: str) -> Organization:
    org = Organization.objects.create(name=f"Epoch cap {plan}")
    tier, _ = SubscriptionTier.objects.get_or_create(name="free")
    OrganizationSubscription.objects.create(
        organization=org, subscription_tier=tier, plan=plan, status="active"
    )
    return org


def _plan_default(feature: str, plan: str, value: int) -> None:
    PlanEntitlement.objects.create(feature=feature, plan=plan, value_int=value)


def _ee_plan_defaults() -> None:
    """The rows sync_billing_config writes from ee's current billing.yaml."""
    for plan, dollars in (
        (PlanChoices.FREE, 15),
        (PlanChoices.SCALE, 2500),
        (PlanChoices.ENTERPRISE, -1),
    ):
        _plan_default(USD, plan, dollars)
        _plan_default(OLD, plan, dollars)


def _cap(org: Organization) -> int:
    return harness_usage.epoch_org_limits(org.id).monthly_spend_credits


def test_developer_plan_resolves_to_15_dollars(cloud):
    _ee_plan_defaults()
    assert _cap(_org(PlanChoices.FREE)) == 15
    assert _cap(_org(PlanChoices.SCALE)) == 2500


def test_older_ee_with_only_the_old_key_still_reads_dollars(cloud):
    _plan_default(OLD, PlanChoices.FREE, 15)
    assert _cap(_org(PlanChoices.FREE)) == 15


def test_org_override_on_the_old_key_beats_the_usd_plan_default(cloud):
    _ee_plan_defaults()
    org = _org(PlanChoices.FREE)
    PlanEntitlement.objects.create(
        feature=OLD, plan=PlanChoices.FREE, value_int=40, organization=org
    )
    assert _cap(org) == 40


def test_org_override_on_the_usd_key_beats_one_on_the_old_key(cloud):
    _ee_plan_defaults()
    org = _org(PlanChoices.FREE)
    PlanEntitlement.objects.create(
        feature=OLD, plan=PlanChoices.FREE, value_int=40, organization=org
    )
    PlanEntitlement.objects.create(
        feature=USD, plan=PlanChoices.FREE, value_int=60, organization=org
    )
    assert _cap(org) == 60


def test_usd_plan_default_beats_the_old_key_plan_default(cloud):
    _plan_default(USD, PlanChoices.FREE, 15)
    _plan_default(OLD, PlanChoices.FREE, 1500)
    assert _cap(_org(PlanChoices.FREE)) == 15


def test_unlimited_stays_unlimited(cloud):
    _ee_plan_defaults()
    assert _cap(_org(PlanChoices.ENTERPRISE)) == -1
    org = _org(PlanChoices.FREE)
    PlanEntitlement.objects.create(
        feature=OLD, plan=PlanChoices.FREE, value_int=-1, organization=org
    )
    assert _cap(org) == -1


def test_deleted_override_is_ignored_and_settings_fill_no_configuration(cloud):
    _ee_plan_defaults()
    org = _org(PlanChoices.FREE)
    PlanEntitlement.objects.create(
        feature=OLD,
        plan=PlanChoices.FREE,
        value_int=40,
        organization=org,
        deleted=True,
    )
    assert _cap(org) == 15
    # A plan with no row on either key falls back to the settings cap.
    assert _cap(_org(PlanChoices.BOOST)) == 777
