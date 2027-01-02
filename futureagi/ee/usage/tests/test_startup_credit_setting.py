"""The credit of the Startup Plan is one entry of billing.yaml."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from accounts.models.organization import Organization
from ee.usage.schemas.billing_config import (
    BillingConfigSchema,
    MonthlyCreditConfig,
    PlanConfig,
)
from ee.usage.services.config import BillingConfig
from ee.usage.services.scoped_credits import (
    apply_startup_plan_preset,
    startup_credit_label,
)


@pytest.fixture
def startup_entry(monkeypatch):
    """Sets ``plans.startup.monthly_credit``; None is a file that names none."""

    def use(entry):
        plan = {"display_name": "Startup Plan", "platform_fee": 0, "usage_caps": "soft"}
        if entry is not None:
            plan["monthly_credit"] = entry
        schema = BillingConfigSchema.model_construct(
            plans={"startup": PlanConfig(**plan)}
        )
        monkeypatch.setattr(BillingConfig, "_instance", BillingConfig(schema))

    return use


@pytest.fixture
def enroll(db):
    def run(**named):
        with patch(
            "ee.usage.services.scoped_credits.scoped_credit_netting_available",
            return_value=True,
        ):
            company = Organization.objects.create(name="Startup")
            return apply_startup_plan_preset(company, **named)["grant"]

    return run


def test_a_file_without_the_entry_gives_what_it_gave(startup_entry, enroll):
    startup_entry(None)

    grant = enroll()

    assert grant.monthly_amount_usd == Decimal("1000.00")
    assert grant.total_months == 12
    assert sorted(grant.eligible_categories) == ["evaluate", "observe"]
    assert startup_credit_label() == "$1,000/mo Observe + Evaluate · 12 mo"


def test_the_entry_sets_the_amount_the_months_and_the_kinds(startup_entry, enroll):
    startup_entry({"amount_usd": 2083.5, "months": 6, "categories": ["observe"]})

    grant = enroll()

    assert grant.monthly_amount_usd == Decimal("2083.50")
    assert grant.remaining_balance_usd == Decimal("2083.50")
    assert grant.total_months == 6
    assert grant.eligible_categories == ["observe"]
    assert startup_credit_label() == "$2,083.50/mo Observe · 6 mo"


def test_what_the_caller_names_goes_before_the_entry(startup_entry, enroll):
    startup_entry({"amount_usd": 500, "months": 6})

    grant = enroll(monthly_credit_usd=750, duration_months=0)

    assert grant.monthly_amount_usd == Decimal("750.00")
    assert not grant.total_months
    assert grant.expires_at is None


@pytest.mark.parametrize(
    "entry", [{"amount_usd": 0}, {"amount_usd": -1}, {"months": 0}, {"categories": []}]
)
def test_an_entry_that_gives_nothing_is_refused_when_the_file_is_read(entry):
    with pytest.raises(ValidationError):
        MonthlyCreditConfig(**entry)
