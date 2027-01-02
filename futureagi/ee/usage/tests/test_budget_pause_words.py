"""What people read when a budget of their organization has stopped the usage."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ee.usage.models.usage import UsageBudget
from ee.usage.services import metering

pytestmark = pytest.mark.django_db

WHO = " An owner or admin can raise it under Settings > Billing."
ACCOUNT_TEAM = " Contact your account team to raise it."
NO_MORE = (
    " Your organization's contract allows no more than $300.00. Contact your "
    "account team to raise that."
)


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


def _contract(organization, **more):
    from ee.usage.models.custom_billing import OrganizationBillingContract

    return OrganizationBillingContract.objects.create(
        organization=organization,
        plan_key="enterprise",
        plan_display_name="Acme",
        status=more.pop("status", "active"),
        hard_spend_cap_usd=more.pop("cap", 300),
        **more,
    )


@pytest.fixture
def pause(organization, monkeypatch):
    """The billing service looks at a spend of $350 and sets the pause, or not."""
    enforcement = pytest.importorskip("ee.cloud.billing.budget_enforcement")
    monkeypatch.setenv("BILLING_V2_CONTRACT_SPEND_CAPS_ENABLED", "true")
    monkeypatch.setattr(enforcement, "_total_spend", lambda *a, **k: (350, 350))
    monkeypatch.setattr(enforcement, "_fire_budget_action", lambda *a, **k: None)
    org_id = str(organization.id)

    def look():
        enforcement.evaluate_total_spend_budget(org_id, enforcement.current_period())
        result = metering._budget_pause_refusal(org_id, "total_spend")
        assert result is not None
        return result.reason

    yield look
    redis = metering.get_redis()
    for key in redis.scan_iter(f"*{org_id}*"):
        redis.delete(key)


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
    organization, pause, own_limit
):
    """As the billing service notes it. A higher limit of one's own does not help."""
    _contract(organization)
    if own_limit:
        _budget(
            organization,
            "total_spend",
            "Spend limit (hard cap)",
            threshold_value=own_limit,
        )

    assert pause() == (
        "Usage is paused, because the spend limit of $300.00 in your organization's "
        "contract is reached." + ACCOUNT_TEAM
    )


@pytest.mark.parametrize(
    ("saved", "said"),
    [
        ({"alert_thresholds": [50, 80, 100]}, "the monthly spend limit of $300.00"),
        ({"hard_cap_usd": 300}, "the monthly spend limit of $300.00"),
        ({"hard_cap_usd": 200}, "the monthly spend limit of $200.00"),
        (None, 'the budget "Everything" of $300.00'),
    ],
)
def test_nobody_is_sent_to_raise_a_limit_that_the_contract_holds_down(
    organization, pause, saved, said
):
    """The spend is above the contract's limit, and Billing saves no higher one."""
    pytest.importorskip("ee.cloud.billing.billing_v2_views")
    from ee.cloud.billing import billing_v2_views, pricing_v2

    _contract(organization)
    if saved:
        billing_v2_views.apply_spend_limit(organization, **saved)
    else:
        _budget(organization, "total_spend", "Everything", threshold_value=300)
    assert pause() == f"Usage is paused, because {said} is reached." + NO_MORE

    with pytest.raises(pricing_v2.PricingV2Error, match="contract limit of .300.00"):
        billing_v2_views.apply_spend_limit(organization, hard_cap_usd=500)
    billing_v2_views.apply_spend_limit(organization, hard_cap_usd=300)
    assert pause().endswith(NO_MORE)


def test_a_limit_below_that_of_the_contract_can_be_raised(
    organization, pause, monkeypatch
):
    pytest.importorskip("ee.cloud.billing.billing_v2_views")
    from ee.cloud.billing import billing_v2_views, budget_enforcement

    monkeypatch.setattr(budget_enforcement, "_total_spend", lambda *a, **k: (250, 250))
    _contract(organization)
    billing_v2_views.apply_spend_limit(organization, hard_cap_usd=200)
    assert pause() == (
        "Usage is paused, because the monthly spend limit of $200.00 is reached." + WHO
    )

    billing_v2_views.apply_spend_limit(organization, hard_cap_usd=300)
    org_id = str(organization.id)
    assert metering._budget_pause_refusal(org_id, "total_spend") is None


@pytest.mark.parametrize(
    ("limit", "spend", "contract", "who"),
    [
        ("300", "300", {}, NO_MORE),
        ("300", None, {}, NO_MORE),
        ("200", "300", {}, NO_MORE),
        ("200", "299.99", {}, WHO),
        ("200", None, {}, WHO),
        ("300", "350", {"cap": None}, WHO),
        ("300", "350", {"status": "draft"}, WHO),
        ("300", "350", {"contract_end_date": date(2020, 1, 1)}, WHO),
    ],
)
def test_who_can_help_depends_on_the_contract(
    organization, refusal, limit, spend, contract, who
):
    _contract(organization, **contract)
    name = "Spend limit (hard cap)"
    noted = {"budget_action": "pause", "name": name, "threshold": limit}
    if spend:
        noted["message"] = f"{name}: total_spend at {spend} (threshold: {limit})"

    assert refusal("total_spend", noted) == (
        f"Usage is paused, because the monthly spend limit of ${limit}.00 is reached."
        + who
    )


@pytest.mark.parametrize(
    "damage", [{"threshold": "NaN"}, {"threshold": "Infinity"}, {"name": None}]
)
def test_a_damaged_note_is_not_shown(organization, refusal, damage):
    _contract(organization, cap=None)
    noted = {"budget_action": "pause", "name": "Everything", "threshold": "300"}

    assert refusal("total_spend", noted | damage) == (
        "Usage is paused, because the monthly spend limit of your organization is "
        "reached." + WHO
    )


def test_the_contract_counts_also_when_the_note_is_lost(organization, refusal):
    _contract(organization)
    assert refusal("total_spend").endswith(NO_MORE)


def test_a_contract_that_cannot_be_read_hides_no_limit(refusal):
    from ee.usage.models.custom_billing import OrganizationBillingContract

    noted = {"budget_action": "pause", "name": "Everything", "threshold": "300"}
    with patch.object(
        OrganizationBillingContract.objects, "filter", side_effect=RuntimeError
    ):
        assert refusal("total_spend", noted) == (
            'Usage is paused, because the budget "Everything" of $300.00 is reached.'
            + WHO
        )


@pytest.mark.parametrize("scope", ["ai_credits", "a_name_that_nobody_knows"])
def test_no_inner_name_is_shown(organization, refusal, scope):
    said = refusal(scope)

    assert "because a budget of your organization is reached." + WHO in said
    assert scope not in said
