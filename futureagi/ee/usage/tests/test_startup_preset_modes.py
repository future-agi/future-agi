"""``apply_startup_plan_preset``: one credit for the whole programme, a given last day, and
a limit in the contract. Without these options it gives what it gave before."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.utils import timezone

from accounts.models.organization import Organization
from ee.usage.models.custom_billing import (
    OrganizationBillingContract,
    ScopedCreditGrant,
)
from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier
from ee.usage.services.scoped_credits import (
    apply_startup_plan_preset,
    refill_due_monthly_scoped_credits,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _on_cloud():
    with patch(
        "ee.usage.services.scoped_credits.scoped_credit_netting_available",
        return_value=True,
    ):
        yield


@pytest.fixture
def org():
    return Organization.objects.create(name="beta-startup")


def test_once_is_given_one_time(org):
    end = date(2099, 6, 30)
    expires = datetime(2099, 7, 6, tzinfo=UTC)
    given = apply_startup_plan_preset(
        org,
        monthly_credit_usd=Decimal("920"),
        grant_mode="once",
        end_date=end,
        credit_expires_at=expires,
        hard_spend_cap_usd=Decimal("87"),
    )

    contract, grant = given["contract"], given["grant"]
    assert contract.contract_end_date == end
    assert contract.hard_spend_cap_usd == Decimal("87")
    assert (grant.grant_cadence, grant.total_months) == ("one_time", None)
    assert grant.expires_at == expires
    grant.remaining_balance_usd = Decimal("5")
    grant.save()
    refill_due_monthly_scoped_credits(now=timezone.now() + timedelta(days=62))
    again = apply_startup_plan_preset(org, grant_mode="once", end_date=end)
    assert again["grant"].pk == grant.pk
    grant.refresh_from_db()
    assert grant.remaining_balance_usd == Decimal("5")


def test_a_last_day_alone_ends_the_credit_after_it(org):
    given = apply_startup_plan_preset(org, end_date=date(2099, 6, 30))
    assert given["grant"].grant_cadence == "monthly"
    assert given["grant"].expires_at == datetime(2099, 7, 1, tzinfo=UTC)


def test_without_options_it_is_as_before(org):
    now = timezone.now()
    given = apply_startup_plan_preset(org, now=now)
    contract, grant = given["contract"], given["grant"]
    assert grant.name == "Startup Plan Monthly Credits"
    assert (grant.grant_cadence, grant.total_months) == ("monthly", 12)
    assert (grant.expires_at.year, grant.expires_at.month) == (now.year + 1, now.month)
    assert contract.hard_spend_cap_usd is None


def test_an_unknown_mode_gives_nothing(org):
    with pytest.raises(ValueError, match="monthly or once"):
        apply_startup_plan_preset(org, grant_mode="weekly")
    assert not org.scoped_credit_grants.exists()


@pytest.mark.parametrize("how", ["raises", "no row"])
def test_a_plan_that_cannot_be_stored_leaves_no_contract_and_no_credit(org, how):
    """Else the usage would be charged by the plan before, beside an active credit."""
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    OrganizationSubscription.objects.filter(organization=org).delete()
    OrganizationSubscription.objects.create(
        organization=org, subscription_tier=tier, plan="payg"
    )
    rows = type(OrganizationSubscription.objects.all())
    real = rows.update

    def fails(self, **values):
        if self.model is OrganizationSubscription and "plan" in values:
            if how == "raises":
                raise OperationalError("the connection is gone")
            return 0
        return real(self, **values)

    with (
        patch.object(rows, "update", fails),
        pytest.raises((OperationalError, RuntimeError)),
    ):
        apply_startup_plan_preset(org, grant_mode="once", end_date=date(2099, 6, 30))

    assert OrganizationSubscription.objects.get(organization=org).plan == "payg"
    assert not OrganizationBillingContract.objects.filter(organization=org).exists()
    assert not ScopedCreditGrant.objects.filter(organization=org).exists()

    assert apply_startup_plan_preset(org)["applied"]
    assert OrganizationSubscription.objects.get(organization=org).plan == "startup"
