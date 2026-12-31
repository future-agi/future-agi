"""Eval rate limits follow the organization's current plan.

A Free organization gets the free eval caps. Pay-as-you-go, Boost and Scale
get the paid eval limits (the custom tier's rows) on the next call after the
plan changes, with nothing to clear, and a downgrade to Free returns to the
free caps. Only eval calls change: other call types keep their tier's limits.
"""

import pytest

from ee.usage.deployment import DeploymentMode
from ee.usage.models.usage import (
    APICallLog,
    APICallType,
    OrganizationSubscription,
    PlanChoices,
    RateLimit,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from ee.usage.utils.usage_entries import (
    check_if_api_call_is_rate_limited,
    create_organization_subscription_if_not_exists,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

pytestmark = pytest.mark.django_db

# The SDK eval path logs an evaluator type; dataset evals share one pool.
EVAL_CALL_TYPES = [
    APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
    APICallTypeChoices.DATASET_EVALUATION.value,
]
OTHER_CALL_TYPE = APICallTypeChoices.DATASET_RUN_PROMPT.value
PAID_PLANS = [PlanChoices.PAYG.value, PlanChoices.BOOST.value, PlanChoices.SCALE.value]

FREE_MINUTE_LIMIT = 1
PAID_MINUTE_LIMIT = 3
WIDE = {"hour_limit": 100, "day_limit": 100, "month_limit": 100}


def _paid_tier():
    name = SubscriptionTierChoices.CUSTOM.value
    tier = SubscriptionTier.objects.filter(name=name).first()
    if tier is None:
        tier = SubscriptionTier.objects.create(name=name, description="Custom Tier")
    return tier


@pytest.fixture
def limits(organization, monkeypatch):
    """Free-tier rows allow one call a minute; the paid rows allow three."""
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    subscription = create_organization_subscription_if_not_exists(organization)
    tiers = (
        (subscription.subscription_tier, FREE_MINUTE_LIMIT),
        (_paid_tier(), PAID_MINUTE_LIMIT),
    )
    for name in (*EVAL_CALL_TYPES, OTHER_CALL_TYPE):
        call_type, _ = APICallType.objects.get_or_create(name=name)
        for tier, minute_limit in tiers:
            RateLimit.objects.update_or_create(
                api_call_type=call_type,
                subscription_tier=tier,
                organization=None,
                defaults={"minute_limit": minute_limit, **WIDE},
            )
    return subscription


def _set_plan(organization, plan):
    # What a plan change writes: the plan only, the legacy tier is unchanged.
    OrganizationSubscription.objects.filter(organization=organization).update(plan=plan)


def _log_calls(organization, name, count):
    call_type = APICallType.objects.get(name=name)
    for _ in range(count):
        APICallLog.objects.create(
            organization=organization,
            api_call_type=call_type,
            cost=0,
            status=APICallStatusChoices.SUCCESS.value,
            source="sdk",
        )


def _check(organization, name):
    return check_if_api_call_is_rate_limited(organization, name, "sdk")


@pytest.mark.parametrize("call_type", EVAL_CALL_TYPES)
def test_free_plan_gets_the_free_cap(organization, limits, call_type):
    _log_calls(organization, call_type, FREE_MINUTE_LIMIT)

    limited, config = _check(organization, call_type)

    assert limited is True
    assert config["window"] == "minute"
    assert config["limit"] == FREE_MINUTE_LIMIT


@pytest.mark.parametrize("plan", PAID_PLANS)
@pytest.mark.parametrize("call_type", EVAL_CALL_TYPES)
def test_upgrade_lifts_the_free_cap_on_the_next_call(
    organization, limits, call_type, plan
):
    _log_calls(organization, call_type, FREE_MINUTE_LIMIT)
    assert _check(organization, call_type)[0] is True

    _set_plan(organization, plan)

    assert _check(organization, call_type) == (False, {})
    _log_calls(organization, call_type, PAID_MINUTE_LIMIT - FREE_MINUTE_LIMIT)
    limited, config = _check(organization, call_type)
    assert limited is True
    assert config["limit"] == PAID_MINUTE_LIMIT
    subscription = OrganizationSubscription.objects.get(organization=organization)
    assert subscription.subscription_tier_id == limits.subscription_tier_id


@pytest.mark.parametrize("call_type", EVAL_CALL_TYPES)
def test_downgrade_returns_to_the_free_cap(organization, limits, call_type):
    _set_plan(organization, PlanChoices.PAYG.value)
    _log_calls(organization, call_type, FREE_MINUTE_LIMIT)
    assert _check(organization, call_type) == (False, {})

    _set_plan(organization, PlanChoices.FREE.value)

    limited, config = _check(organization, call_type)
    assert limited is True
    assert config["limit"] == FREE_MINUTE_LIMIT


def test_other_call_types_keep_their_tier_limits_on_a_paid_plan(organization, limits):
    _set_plan(organization, PlanChoices.PAYG.value)
    _log_calls(organization, OTHER_CALL_TYPE, FREE_MINUTE_LIMIT)

    limited, config = _check(organization, OTHER_CALL_TYPE)

    assert limited is True
    assert config["limit"] == FREE_MINUTE_LIMIT


@pytest.mark.parametrize("call_type", EVAL_CALL_TYPES)
def test_paid_plan_without_a_paid_row_is_not_held_to_the_free_cap(
    organization, limits, call_type
):
    # As for any call type with no limit row: the call is not limited.
    RateLimit.objects.filter(
        api_call_type__name=call_type,
        subscription_tier=_paid_tier(),
        organization=None,
    ).delete()
    _set_plan(organization, PlanChoices.PAYG.value)
    _log_calls(organization, call_type, FREE_MINUTE_LIMIT)

    assert _check(organization, call_type) == (False, {})


def test_missing_paid_tier_fails_open_with_an_error_log(organization, limits):
    """Without the paid tier the call is not limited, and that fail-open is
    logged at error level so it can be alerted on."""
    from structlog.testing import capture_logs

    call_type = APICallTypeChoices.TURING_LARGE_EVALUATOR.value
    SubscriptionTier.objects.filter(name=SubscriptionTierChoices.CUSTOM.value).delete()
    _set_plan(organization, PlanChoices.PAYG.value)
    _log_calls(organization, call_type, FREE_MINUTE_LIMIT)

    with capture_logs() as logs:
        result = _check(organization, call_type)

    assert result == (False, {})
    events = [e for e in logs if e.get("event") == "paid_eval_limit_tier_missing"]
    assert [(e["log_level"], e["plan"]) for e in events] == [
        ("error", PlanChoices.PAYG.value)
    ]
    assert events[0]["organization_id"] == str(organization.id)


@pytest.mark.parametrize(
    ("marketplace_plan", "plan"),
    [("payg", PlanChoices.PAYG.value), ("scale", PlanChoices.SCALE.value)],
)
def test_the_marketplace_plan_writer_lifts_the_cap_and_free_restores_it(
    organization, limits, marketplace_plan, plan
):
    """The plan writers in this repository: the Marketplace entitlement
    handler maps the purchased plan id and writes it, and the downgrade
    writes Free. The eval limit follows each write on the next call."""
    from accounts import gcp_marketplace_events as events
    from accounts.models.gcp_marketplace import GCPMarketplaceEntitlement

    call_type = APICallTypeChoices.TURING_LARGE_EVALUATOR.value
    _log_calls(organization, call_type, FREE_MINUTE_LIMIT)
    assert _check(organization, call_type)[0] is True

    events._apply_plan(
        GCPMarketplaceEntitlement(
            entitlement_id="synthetic-entitlement",
            organization=organization,
            plan_id=marketplace_plan,
        )
    )

    subscription = OrganizationSubscription.objects.get(organization=organization)
    assert subscription.plan == plan
    assert _check(organization, call_type) == (False, {})

    events._downgrade_org_to_free(organization.id)

    subscription.refresh_from_db()
    assert subscription.plan == PlanChoices.FREE.value
    limited, config = _check(organization, call_type)
    assert limited is True
    assert config["limit"] == FREE_MINUTE_LIMIT
