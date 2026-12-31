"""Limits and shown prices count what the organization's plan is billed.

billing.yaml rates model cost at 1.0. Plans sold before Pricing V2 pay 20% on top,
which only the usage consumer adds. Every event stays at cost, so nobody pays the 20%
twice, and every number shown or checked before the event includes it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

consumer = pytest.importorskip("ee.cloud.billing.consumer")

from ee.agenthub.insights import billing as insights  # noqa: E402
from ee.agenthub.insights.llm import Spend  # noqa: E402
from ee.agenthub.topics import billing as topics  # noqa: E402
from ee.usage.schemas.events import CheckResult  # noqa: E402
from ee.usage.services.plan_credits import billed_credits  # noqa: E402

PLANS = pytest.mark.parametrize(
    ("old_plan", "markup"), [(True, 1.2), (False, 1.0)], ids=["old-plan", "new-plan"]
)


@pytest.fixture
def cloud(monkeypatch, old_plan):
    """Cloud as released: a markup of 1.0, and an organization on ``old_plan``."""
    from ee.usage.deployment import DeploymentMode
    from ee.usage.schemas.billing_config import BillingConfigSchema
    from ee.usage.services.config import BillingConfig

    config = BillingConfig(
        BillingConfigSchema(
            plans={},
            dimensions={},
            pricing_tiers={},
            entitlements={},
            api_call_types={},
            ee_bands={},
            ai_credit_models={},
            ai_cost_markup=Decimal("1.0"),
            eval_per_run_fee=Decimal("0.0005"),
        )
    )
    events, checked = [], []

    def check_usage(org_id, event_type, amount=0):
        checked.append(amount)
        return CheckResult(allowed=True)

    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    monkeypatch.setattr(BillingConfig, "get", staticmethod(lambda: config))
    monkeypatch.setattr(consumer, "_org_uses_v2_first", lambda *_: not old_plan)
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    monkeypatch.setattr("ee.usage.services.metering.check_usage", check_usage)
    monkeypatch.setattr(
        "ee.usage.services.budgets.with_pause_budgets", lambda org_id, result, _: result
    )

    def booked():
        """What the consumer books for the events sent, in credits."""
        return [
            consumer._legacy_plan_credits(e.amount, e.event_type, e.properties)
            if old_plan
            else e.amount
            for e in events
        ]

    return SimpleNamespace(events=events, checked=checked, booked=booked)


@PLANS
@pytest.mark.parametrize(
    ("sent", "event_type", "properties", "old_plan_pays"),
    [
        pytest.param(100.0, "insights_report", {"raw_cost_usd": "1"}, 120.0, id="cost"),
        pytest.param(0.05, "jev_evaluator", {}, 0.06, id="instant-eval"),
        pytest.param(120.0, "agent_fix", {"raw_cost_usd": "1"}, 120.0, id="marked-up"),
        pytest.param(1.0, "turing_large", {"raw_cost_usd": "0.0"}, 1.0, id="no-cost"),
        pytest.param(5.0, "insights_report", {}, 5.0, id="flat"),
    ],
)
def test_the_markup_is_counted_once_and_only_on_an_old_plan(
    cloud, old_plan, markup, sent, event_type, properties, old_plan_pays
):
    credits = billed_credits("org", sent, event_type, properties)
    assert credits == pytest.approx(old_plan_pays if old_plan else sent)


def test_no_organization_or_no_cloud_billing_adds_nothing(monkeypatch):
    import sys

    assert billed_credits(None, 100.0, "", {"raw_cost_usd": 1}) == 100.0
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.consumer", None)
    assert billed_credits("org", 100.0, "", {"raw_cost_usd": 1}) == 100.0


def test_missing_legacy_plan_credits_fails_loudly(monkeypatch):
    monkeypatch.delattr(consumer, "_legacy_plan_credits")
    with pytest.raises(ImportError):
        billed_credits("org", 100.0, "insights_report", {"raw_cost_usd": "1"})


def test_cloud_billing_exports_expected_symbols(monkeypatch):
    from ee.cloud.billing import entitlements_v2, existing_companies
    from ee.usage.services import metering

    assert callable(consumer._legacy_plan_credits)
    assert callable(consumer._org_uses_v2_first)
    assert callable(entitlements_v2.existing_free_allowances)
    assert callable(entitlements_v2.contract_sets_limits)
    assert callable(existing_companies.kept_monthly_amounts)

    monkeypatch.delattr(entitlements_v2, "existing_free_allowances")
    with pytest.raises(ImportError):
        metering._existing_free_allowances("org")

    monkeypatch.delattr(entitlements_v2, "contract_sets_limits")
    with pytest.raises(ImportError):
        metering._contract_sets_limits("org")


def test_a_plan_that_cannot_be_read_keeps_the_amount(monkeypatch):
    def down(*_):
        raise ConnectionError("database down")

    monkeypatch.setattr(consumer, "_org_uses_v2_first", down)
    assert billed_credits("org", 100.0, "", {"raw_cost_usd": 1}) == 100.0


@PLANS
def test_an_insights_step_is_estimated_checked_and_booked_the_same(
    cloud, old_plan, markup
):
    org = SimpleNamespace(id="org")
    shown = insights.credits(0.5, org.id)
    assert shown == pytest.approx(50 * markup)
    assert insights.check(org, 0.5) is None
    assert cloud.checked == [pytest.approx(shown)]

    charged = insights.charge(org.id, 0.5, source="insights_report", source_id="run")
    assert cloud.events[0].amount == pytest.approx(50), "the event is at cost"
    assert cloud.booked() == [pytest.approx(shown)]
    assert charged == pytest.approx(shown)


@PLANS
def test_the_largest_sample_is_the_one_the_plan_can_pay(cloud, old_plan, markup):
    left = insights.credits(insights.run_cost(200), "org") + 1e-3
    fits = insights.largest_sample(left, 10, 500, org_id="org")
    assert fits is not None and 200 <= fits < 500
    assert insights.credits(insights.run_cost(fits), "org") <= left


@pytest.mark.django_db
@PLANS
@pytest.mark.parametrize("sent_at_once", [True, False], ids=["sent", "left-behind"])
def test_a_topics_cap_counts_what_is_booked(
    cloud, old_plan, markup, sent_at_once, organization, workspace
):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig, TopicCreditEntry

    project = Project.objects.create(
        name="Support bot",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    send = topics.owe_units(organization, project, 5, Spend(cost_usd=0.05), "drain:1")
    if sent_at_once:
        send()
    else:
        TopicCreditEntry.objects.update(
            occurred_at=datetime.now(UTC) - timedelta(minutes=20)
        )
        assert topics.send_unsent() == 1
    assert cloud.booked() == [pytest.approx(5 * markup)]
    assert float(TopicCreditEntry.objects.get().credits) == pytest.approx(5 * markup)


@PLANS
def test_an_eval_tasks_weekly_limit_counts_what_is_billed(cloud, old_plan, markup):
    from tracer.services.eval_tasks.costs import billable_eval_cost

    usd = billable_eval_cost({"total_cost": 0.5}, org_id="org")
    assert float(usd) == pytest.approx(0.5005 * markup)


@PLANS
def test_a_tool_evaluation_counts_what_is_billed(cloud, old_plan, markup):
    from simulate.services.harness_usage import ai_credits_for_usd

    assert ai_credits_for_usd(0.5, "org") == pytest.approx(50 * markup)
    # A call with no known cost is one flat credit on every plan.
    assert ai_credits_for_usd(0, "org") == 1.0
