"""The free row limit is for the free plan only.

Buying a plan sets ``plan`` and leaves the older subscription tier on Free, so
the row limit must not be read from that tier alone.
"""

import pytest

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
