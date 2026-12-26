"""What people read when a budget of their organization has stopped the usage."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from ee.usage.models.usage import UsageBudget
from ee.usage.services import metering

pytestmark = pytest.mark.django_db

WHO = " An owner or admin can raise it under Settings > Billing."


@pytest.fixture
def refusal(organization):
    redis = MagicMock()
    redis.get.return_value = b"1"

    def ask(scope):
        with patch.object(metering, "get_redis", return_value=redis):
            result = metering._budget_pause_refusal(str(organization.id), scope)
        assert (result.allowed, result.error_code) == (False, "BUDGET_PAUSED")
        return result.reason

    return ask


def _budget(organization, scope, name="Code checks", **more):
    return UsageBudget.objects.create(
        organization=organization,
        scope=scope,
        name=name,
        threshold_value=more.pop("threshold_value", 3),
        action=more.pop("action", "pause"),
        **more,
    )


def test_it_names_the_budget_and_what_is_paused(organization, refusal):
    _budget(
        organization, "ai_credits", "Only a mail", action="notify", threshold_value=1
    )
    _budget(organization, "ai_credits", "Later", threshold_value=9)
    _budget(organization, "ai_credits")
    name = metering.BillingConfig.get().get_dimension("ai_credits").display_name

    assert refusal("ai_credits") == (
        f'{name}: usage is paused, because the budget "Code checks" is reached.' + WHO
    )


def test_the_monthly_spend_limit_is_not_called_a_budget(organization, refusal):
    """Both pause everything. A budget says when it was reached, the limit does not."""
    _budget(organization, "total_spend", "Everything", threshold_value=500)
    assert refusal("total_spend") == (
        "Usage is paused, because the monthly spend limit of your organization is "
        "reached." + WHO
    )

    UsageBudget.objects.update(last_triggered_period=metering._get_current_period())
    assert refusal("total_spend") == (
        'Usage is paused, because the budget "Everything" is reached.' + WHO
    )


@pytest.mark.parametrize("scope", ["ai_credits", "a_name_that_nobody_knows"])
def test_no_inner_name_is_shown(organization, refusal, scope):
    said = refusal(scope)

    assert "because a budget of your organization is reached." + WHO in said
    assert scope not in said
