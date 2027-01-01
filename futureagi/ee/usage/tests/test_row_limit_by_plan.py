"""The free row limit is for the free plan only.

Buying a plan sets ``plan`` and a contract sets neither, and both leave the older
subscription tier as it is, so no limit must be read from that tier alone.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from ee.usage.models.custom_billing import OrganizationBillingContract
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanChoices,
    ResourceLimits,
    ResourceType,
    ResourceTypeChoices,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from ee.usage.utils import usage_entries

pytestmark = pytest.mark.django_db

ROWS = ResourceTypeChoices.ROWS.value
FREE, BUSINESS, CUSTOM = 10, 100, 1000
LIMITS = {
    SubscriptionTierChoices.FREE.value: FREE,
    SubscriptionTierChoices.BUSINESS.value: BUSINESS,
    SubscriptionTierChoices.CUSTOM.value: CUSTOM,
}


@pytest.fixture(autouse=True)
def limits(organization, monkeypatch):
    monkeypatch.setattr(usage_entries.DeploymentMode, "is_cloud", lambda: True)
    usage_entries.create_organization_subscription_if_not_exists(organization)
    rows, _ = ResourceType.objects.get_or_create(name=ROWS)
    for name, limit in LIMITS.items():
        tier, _ = SubscriptionTier.objects.get_or_create(name=name)
        ResourceLimits.objects.update_or_create(
            resource_type=rows,
            subscription_tier=tier,
            organization=None,
            defaults={"limit": limit},
        )


def _put_on(organization, plan, tier=SubscriptionTierChoices.FREE.value):
    OrganizationSubscription.objects.filter(organization=organization).update(
        plan=plan, subscription_tier=SubscriptionTier.objects.get(name=tier)
    )


def _limit_of(organization):
    """The first number of rows that is refused, read from the refusal."""
    allowed, detail = usage_entries.check_if_row_limit_reached(organization, 10**9)
    assert allowed is False
    limit = detail["limit"]
    assert usage_entries.check_if_row_limit_reached(organization, limit - 1)[0] is True
    return limit


@pytest.mark.parametrize(
    ("plan", "limit"),
    [
        (PlanChoices.FREE.value, FREE),
        (PlanChoices.PAYG.value, BUSINESS),
        (PlanChoices.BOOST.value, BUSINESS),
        (PlanChoices.SCALE.value, BUSINESS),
        (PlanChoices.STARTUP.value, BUSINESS),
        (PlanChoices.ENTERPRISE.value, CUSTOM),
        (PlanChoices.CUSTOM.value, CUSTOM),
    ],
)
def test_only_the_free_plan_has_the_free_row_limit(organization, plan, limit):
    _put_on(organization, plan)

    assert _limit_of(organization) == limit


def test_a_paid_tier_that_is_already_set_stays(organization):
    _put_on(
        organization, PlanChoices.PAYG.value, tier=SubscriptionTierChoices.CUSTOM.value
    )

    assert _limit_of(organization) == CUSTOM


def test_the_free_limit_is_back_after_a_downgrade(organization):
    _put_on(organization, PlanChoices.PAYG.value)
    assert _limit_of(organization) == BUSINESS

    _put_on(organization, PlanChoices.FREE.value)
    assert _limit_of(organization) == FREE


def _contract(organization, plan_key="enterprise", **more):
    return OrganizationBillingContract.objects.create(
        organization=organization,
        plan_key=plan_key,
        plan_display_name="Agreed",
        status=more.pop("status", "active"),
        **more,
    )


def _agree(organization, limit, resource=ROWS):
    """The number that staff enter for one organization."""
    ResourceLimits.objects.create(
        organization=organization,
        resource_type=ResourceType.objects.get_or_create(name=resource)[0],
        subscription_tier=SubscriptionTier.objects.get(
            name=SubscriptionTierChoices.CUSTOM.value
        ),
        limit=limit,
    )


BASIC = SubscriptionTierChoices.BUSINESS.value


@pytest.mark.parametrize(
    ("plan_key", "tier", "limit"),
    [
        ("enterprise", SubscriptionTierChoices.FREE.value, CUSTOM),
        ("enterprise", BASIC, CUSTOM),
        ("custom", BASIC, CUSTOM),
        ("team", SubscriptionTierChoices.FREE.value, BUSINESS),
        ("startup", SubscriptionTierChoices.FREE.value, BUSINESS),
        ("team", SubscriptionTierChoices.CUSTOM.value, CUSTOM),
        ("developer", SubscriptionTierChoices.FREE.value, FREE),
    ],
)
def test_the_contract_decides_before_the_older_tier(
    organization, plan_key, tier, limit
):
    _put_on(organization, PlanChoices.FREE.value, tier=tier)
    _contract(organization, plan_key)

    assert _limit_of(organization) == limit


@pytest.mark.parametrize(
    "contract",
    [
        {"status": "pending_payment"},
        {"status": "paused"},
        {"contract_end_date": timezone.now().date() - timedelta(days=2)},
        {"deleted": True},
    ],
)
def test_a_contract_that_does_not_stand_decides_nothing(organization, contract):
    _put_on(organization, PlanChoices.FREE.value)
    _contract(organization, **contract)
    _agree(organization, 700)

    assert _limit_of(organization) == FREE


@pytest.mark.parametrize("tier", [SubscriptionTierChoices.FREE.value, BASIC])
@pytest.mark.parametrize("plan_key", ["enterprise", "team"])
def test_the_agreed_number_counts_whatever_the_older_tier_is(
    organization, tier, plan_key
):
    _put_on(organization, PlanChoices.PAYG.value, tier=tier)
    _contract(organization, plan_key)
    _agree(organization, 7000)

    assert _limit_of(organization) == 7000


@pytest.mark.parametrize("plan", [PlanChoices.ENTERPRISE.value, "custom"])
def test_a_contract_plan_on_the_basic_tier_gets_its_own_rows(organization, plan):
    _put_on(organization, plan, tier=BASIC)
    assert _limit_of(organization) == CUSTOM

    _agree(organization, 7000)
    assert _limit_of(organization) == 7000


def _users(organization):
    return usage_entries.check_if_user_creation_is_allowed(
        organization, {"user_count": 10**6}
    )


CHECKS = [
    (ResourceTypeChoices.USERS.value, _users),
    (
        ResourceTypeChoices.KNOWLEDGE_BASE.value,
        usage_entries.check_if_kb_creation_is_allowed,
    ),
    (
        ResourceTypeChoices.OBSERVE.value,
        usage_entries.check_if_observe_creation_is_allowed,
    ),
    (
        ResourceTypeChoices.PROTOTYPES.value,
        usage_entries.check_if_prototype_creation_is_allowed,
    ),
]


@pytest.mark.parametrize(("resource", "check"), CHECKS)
@pytest.mark.parametrize("agreed", [None, 0])
def test_the_other_limits_follow_the_contract_too(
    organization, resource, check, agreed
):
    """Limits of 0, so that the refusal names the number that was read."""
    kind, _ = ResourceType.objects.get_or_create(name=resource)
    ResourceLimits.objects.filter(resource_type=kind).delete()
    for name in LIMITS:
        ResourceLimits.objects.create(
            resource_type=kind,
            subscription_tier=SubscriptionTier.objects.get(name=name),
            limit=50 if name == SubscriptionTierChoices.CUSTOM.value else 0,
        )
    _put_on(organization, PlanChoices.FREE.value)
    if agreed is not None:
        _agree(organization, agreed, resource)
    assert check(organization)[0] is False

    _contract(organization)
    allowed, detail = check(organization)
    if resource == ResourceTypeChoices.USERS.value:
        # A million people are more than any of these numbers.
        assert detail["limit"] == (50 if agreed is None else agreed)
        assert detail["subscription_name"] == SubscriptionTierChoices.CUSTOM.value
    elif agreed is None:
        assert allowed or detail["resource_name"] == ResourceTypeChoices.TRACES.value
    else:
        assert (allowed, detail["limit"]) == (False, agreed)
