"""Budgets on model credits are looked at every minute, not every 15 minutes."""

import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.agentcc_managed import evaluate_credit_budgets_activity

# The activity closes the connection, which breaks a test's own transaction.
pytestmark = pytest.mark.django_db(transaction=True)

BUDGETS = "ee.cloud.billing.budget_enforcement"


def test_it_runs_every_minute():
    (schedule,) = [
        s for s in ALL_SCHEDULES if s.schedule_id == "agentcc-credit-budgets"
    ]
    assert schedule.interval_seconds == 60
    assert schedule.activity_name in _ACTIVITY_REGISTRY


def test_it_looks_at_the_budgets_of_this_month(monkeypatch):
    look = SimpleNamespace(evaluate_credit_budgets_due=lambda period: {"of": period})
    monkeypatch.setitem(sys.modules, BUDGETS, look)

    this_month = f"{datetime.now(tz=UTC):%Y-%m}"
    assert evaluate_credit_budgets_activity() == {"of": this_month}


@pytest.mark.parametrize("package", [None, SimpleNamespace()], ids=["none", "older"])
def test_nothing_happens_where_the_package_does_not_have_it(monkeypatch, package):
    monkeypatch.setitem(sys.modules, BUDGETS, package)

    assert evaluate_credit_budgets_activity() == {}
