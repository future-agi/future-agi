"""A company that pays by a contract is not stopped by the subscription it had before."""

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.conf import settings as _settings

from ee.usage.models.custom_billing import OrganizationBillingContract
from ee.usage.models.usage import (
    OrganizationSubscription,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from ee.usage.services import metering
from ee.usage.services.entitlements import invalidate_plan_caches

# billing.yaml ships only with the private cloud overlay; these tests resolve a
# real call type and plan from it. Without it check_usage knows no call type and
# allows the call.
pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        not os.path.exists(
            getattr(
                _settings,
                "BILLING_CONFIG_PATH",
                os.path.join(_settings.BASE_DIR, "billing.yaml"),
            )
        ),
        reason="billing.yaml ships only with the private cloud overlay",
    ),
]

EVALUATION = "turing_large_evaluator"


def _today(days=0):
    return datetime.now(UTC).date() + timedelta(days=days)


@pytest.fixture
def unpaid(organization):
    """The older subscription: Stripe gave up on its last invoice."""
    tier, _ = SubscriptionTier.objects.get_or_create(
        name=SubscriptionTierChoices.FREE, defaults={"description": "Free"}
    )
    OrganizationSubscription.objects.update_or_create(
        organization=organization,
        deleted=False,
        defaults={"subscription_tier": tier, "plan": "payg", "status": "unpaid"},
    )
    invalidate_plan_caches(str(organization.id))
    yield organization
    invalidate_plan_caches(str(organization.id))


def _contract(organization, status="active", end=None):
    OrganizationBillingContract.objects.create(
        organization=organization,
        plan_key="enterprise",
        plan_display_name="A contract",
        status=status,
        contract_start_date=_today(-60),
        contract_end_date=end,
    )


@pytest.mark.parametrize("last_day", [None, 0, 30], ids=["open", "today", "later"])
def test_an_active_contract_stands_for_the_payment(unpaid, last_day):
    _contract(unpaid, end=None if last_day is None else _today(last_day))

    assert metering.check_usage(str(unpaid.id), EVALUATION).allowed


@pytest.mark.parametrize(
    "contract",
    [None, {"status": "draft"}, {"end": -1}],
    ids=["none", "a draft", "ended yesterday"],
)
def test_without_one_the_unpaid_invoice_blocks(unpaid, contract):
    if contract is not None:
        end = contract.get("end")
        _contract(
            unpaid,
            contract.get("status", "active"),
            None if end is None else _today(end),
        )

    refused = metering.check_usage(str(unpaid.id), EVALUATION)

    assert (refused.allowed, refused.error_code) == (False, "PAYMENT_REQUIRED")
    # Another card does not pay the invoice.
    assert refused.reason == (
        "Your subscription has unpaid invoices. "
        "Pay them on the Billing page to restore access."
    )


@pytest.mark.parametrize("under_contract", [True, False])
def test_what_the_plan_includes_is_published_the_same_way(unpaid, under_contract):
    """The gateway and the trace collector go by these numbers: -1 is no limit."""
    if under_contract:
        _contract(unpaid)
    published = {}
    with (
        patch.object(
            metering,
            "_included_on_cloud_plans",
            return_value=frozenset({"gateway_requests"}),
        ),
        patch.object(
            metering,
            "publish_quota",
            side_effect=lambda _org, dimension, limit: published.update(
                {dimension: limit}
            ),
        ),
    ):
        metering.publish_quotas_for_org(str(unpaid.id), plan="free")

    assert (published["gateway_requests"] == -1) is under_contract
    # The free amounts of the stored plan are no limit under a contract.
    assert (set(published.values()) == {-1}) is under_contract
