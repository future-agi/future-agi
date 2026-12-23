"""Which budgets the 15-minute check looks at again."""

import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from accounts.models import Organization
from ee.usage.models.usage import UsageBudget
from tfc.temporal.schedules.billing import evaluate_budgets_catchup_activity

# The activity closes the connection, which breaks a test's own transaction.
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def evaluated(monkeypatch):
    seen = []
    monkeypatch.setitem(
        sys.modules,
        "ee.cloud.billing.budget_enforcement",
        SimpleNamespace(
            evaluate_budgets_catchup=lambda org, scope, period: seen.append(scope),
            evaluate_total_spend_budget=lambda org, period: seen.append("total_spend"),
        ),
    )
    return seen


def _budget(scope, action, **fields):
    UsageBudget.objects.create(
        organization=Organization.objects.create(name=f"{scope} {action}"),
        name="Limit",
        scope=scope,
        threshold_value=10,
        action=action,
        **fields,
    )


def _this_month():
    return f"{datetime.now(tz=UTC):%Y-%m}"


@pytest.mark.parametrize("scope", ["gateway_requests", "total_spend"])
@pytest.mark.parametrize("action", ["warn", "pause"])
def test_a_budget_in_force_is_checked_again(evaluated, scope, action):
    _budget(scope, action, last_triggered_period=_this_month())

    evaluate_budgets_catchup_activity()

    assert evaluated == [scope]


def test_a_notice_that_was_sent_is_not_checked_again(evaluated):
    _budget("gateway_requests", "notify", last_triggered_period=_this_month())

    evaluate_budgets_catchup_activity()

    assert evaluated == []


@pytest.mark.parametrize("fired", [None, "2026-01"])
def test_a_notice_not_sent_this_month_is_checked(evaluated, fired):
    _budget("gateway_requests", "notify", last_triggered_period=fired)

    evaluate_budgets_catchup_activity()

    assert evaluated == ["gateway_requests"]


def test_a_budget_that_is_off_or_deleted_is_not_checked(evaluated):
    _budget("gateway_requests", "pause", is_active=False)
    _budget("storage", "pause", deleted=True)

    evaluate_budgets_catchup_activity()

    assert evaluated == []
