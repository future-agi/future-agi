"""What people read when a budget of their organization has stopped the usage."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ee.usage.models.usage import UsageBudget
from ee.usage.services import metering

pytestmark = pytest.mark.django_db

WHO = " An owner or admin can raise it under Settings > Billing."
ACCOUNT_TEAM = " Contact your account team to raise it."


@pytest.fixture(autouse=True)
def credits_have_a_name(monkeypatch):
    """The names and units come with the prices, which not every install has."""
    if not metering.BillingConfig.get().get_all_dimensions():
        known = {
            "ai_credits": SimpleNamespace(
                display_name="AI Credits", display_unit="credits"
            )
        }
        monkeypatch.setattr(
            metering.BillingConfig, "get_dimension", lambda _, scope: known[scope]
        )


@pytest.fixture
def refusal(organization):
    redis = MagicMock()

    def ask(scope, noted=None):
        """``noted``: what is written beside the pause about the limit it is for."""
        note = noted and json.dumps(noted).encode()
        redis.get.side_effect = lambda key: note if key.startswith("warn:") else b"1"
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
        f'{name}: usage is paused, because the budget "Code checks" of 3 credits is '
        "reached." + WHO
    )


@pytest.mark.parametrize(
    ("limit", "said"),
    [("1", "1 credit"), ("2.5", "2.5 credits"), ("5000", "5,000 credits")],
)
def test_it_gives_the_limit_in_the_unit_of_the_budget(
    organization, refusal, limit, said
):
    _budget(organization, "ai_credits", threshold_value=limit)

    assert f'the budget "Code checks" of {said} is reached' in refusal("ai_credits")


@pytest.mark.parametrize(
    ("scope", "limit", "said"),
    [
        (
            "eval_code_checks",
            3,
            'Code Evals: usage is paused, because the budget "Code checks" of 3 runs',
        ),
        (
            "eval_judge_runs",
            1,
            'usage is paused, because the budget "Code checks" of 1 run is reached',
        ),
        (
            "ai_feature_usd",
            20,
            'usage is paused, because the budget "Code checks" of $20.00 is reached',
        ),
    ],
)
def test_a_kind_of_usage_of_the_newer_plans_has_its_words_too(
    organization, refusal, scope, limit, said
):
    pytest.importorskip("ee.cloud.billing.budget_words")
    _budget(organization, scope, threshold_value=limit)

    assert said in refusal(scope)


def test_the_monthly_spend_limit_is_not_called_a_budget(organization, refusal):
    """Both pause everything. A budget says when it was reached, the limit does not."""
    _budget(organization, "total_spend", "Everything", threshold_value=500)
    assert refusal("total_spend") == (
        "Usage is paused, because the monthly spend limit of your organization is "
        "reached." + WHO
    )

    UsageBudget.objects.update(last_triggered_period=metering._get_current_period())
    assert refusal("total_spend") == (
        'Usage is paused, because the budget "Everything" of $500.00 is reached.' + WHO
    )


@pytest.mark.parametrize(
    ("name", "limit", "said", "who"),
    [
        ("Spend limit (hard cap)", "1200", "the monthly spend limit of $1,200.00", WHO),
        (
            "Contract spend limit (hard cap)",
            "300",
            "the spend limit of $300.00 in your organization's contract",
            ACCOUNT_TEAM,
        ),
        ("Everything", "42.5", 'the budget "Everything" of $42.50', WHO),
    ],
)
def test_of_several_spend_limits_it_gives_the_one_that_pauses(
    organization, refusal, name, limit, said, who
):
    """A lower limit of the contract marks the organization's own one as reached."""
    _budget(
        organization,
        "total_spend",
        "Spend limit (hard cap)",
        threshold_value=2000,
        last_triggered_period=metering._get_current_period(),
    )
    noted = {"budget_action": "pause", "name": name, "threshold": limit}

    assert refusal("total_spend", noted) == (
        f"Usage is paused, because {said} is reached." + who
    )


@pytest.mark.parametrize("own_limit", [None, 2000, 50000])
def test_a_limit_of_the_contract_is_not_one_to_raise_under_billing(
    organization, monkeypatch, own_limit
):
    """As the billing service notes it. A higher limit of one's own does not help."""
    enforcement = pytest.importorskip("ee.cloud.billing.budget_enforcement")
    from ee.usage.models.custom_billing import OrganizationBillingContract

    monkeypatch.setattr(enforcement, "_total_spend", lambda *a, **k: (350, 350))
    monkeypatch.setattr(enforcement, "_fire_budget_action", lambda *a, **k: None)
    OrganizationBillingContract.objects.create(
        organization=organization,
        plan_key="enterprise",
        plan_display_name="Acme",
        status="active",
        hard_spend_cap_usd=300,
    )
    if own_limit:
        _budget(
            organization,
            "total_spend",
            "Spend limit (hard cap)",
            threshold_value=own_limit,
        )
    org_id = str(organization.id)
    try:
        enforcement.evaluate_total_spend_budget(org_id, enforcement.current_period())
        result = metering._budget_pause_refusal(org_id, "total_spend")
    finally:
        redis = metering.get_redis()
        for key in redis.scan_iter(f"*{org_id}*"):
            redis.delete(key)

    assert result is not None and result.reason == (
        "Usage is paused, because the spend limit of $300.00 in your organization's "
        "contract is reached." + ACCOUNT_TEAM
    )


@pytest.mark.parametrize("scope", ["ai_credits", "a_name_that_nobody_knows"])
def test_no_inner_name_is_shown(organization, refusal, scope):
    said = refusal(scope)

    assert "because a budget of your organization is reached." + WHO in said
    assert scope not in said
