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


@pytest.fixture
def flagged(evaluated):
    """The warnings and pauses that are set in Redis."""
    pairs = set()
    module = sys.modules["ee.cloud.billing.budget_enforcement"]
    module.flagged_budget_scopes = lambda: pairs
    return pairs


def _budget(scope, action, **fields):
    return UsageBudget.objects.create(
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


@pytest.mark.parametrize("scope", ["gateway_requests", "total_spend"])
def test_a_pause_whose_budget_is_gone_is_checked(evaluated, flagged, scope):
    budget = _budget(scope, "pause", deleted=True)
    flagged.add((str(budget.organization_id), scope))

    evaluate_budgets_catchup_activity()

    assert evaluated == [scope]


def test_a_paused_budget_in_force_is_checked_once(evaluated, flagged):
    budget = _budget("gateway_requests", "pause", last_triggered_period=_this_month())
    flagged.add((str(budget.organization_id), "gateway_requests"))

    evaluate_budgets_catchup_activity()

    assert evaluated == ["gateway_requests"]


def test_budgets_are_checked_when_the_flags_cannot_be_read(evaluated, flagged):
    def unreadable():
        raise ConnectionError

    module = sys.modules["ee.cloud.billing.budget_enforcement"]
    module.flagged_budget_scopes = unreadable
    _budget("gateway_requests", "pause")

    evaluate_budgets_catchup_activity()

    assert evaluated == ["gateway_requests"]
