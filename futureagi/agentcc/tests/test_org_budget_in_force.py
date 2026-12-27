"""The Set Budget dialog's budgets as the gateway enforces them.

Of Organization and Hard limit, the one saved last is in force. Entries stored
by earlier versions carry a save time but no mark: for them Organization stays
in force, so the upgrade itself never starts to block an organization. The web
app reads the same rule (budgetLevels.R7Budget.test.jsx).
"""

from unittest.mock import patch

import pytest

from agentcc.contracts.gateway_admin import BudgetsConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.budget_periods import effective_budget_periods
from agentcc.services.config_push import _transform_budgets, validate_org_config

SET_BUDGET = "/agentcc/gateways/default/set-budget/"
REMOVE_BUDGET = "/agentcc/gateways/default/remove-budget/"
T1 = "2026-12-01T08:00:00.000Z"
T2 = "2026-12-01T09:00:00.000Z"


def _pushed(budgets):
    """What the gateway gets, through the contract that refuses unknown fields."""
    return BudgetsConfig.model_validate(_transform_budgets(budgets)).model_dump(
        exclude_none=True
    )


def _dialog(limit, on_exceed="block", saved_at=T1, alert_threshold=80, **extra):
    """What SetBudgetDialog.jsx sends as ``config``."""
    return {
        "limit": limit,
        "alert_threshold": alert_threshold,
        "on_exceed": on_exceed,
        "saved_at": saved_at,
        **extra,
    }


# --- Which budget is in force ------------------------------------------------


@pytest.mark.unit
def test_budgets_stored_before_the_mark_are_enforced_as_before():
    """A later Hard limit stored by v1.68.0 must not start to block now."""
    pushed = _pushed(
        {
            "enabled": True,
            "org_limit": _dialog(1000, "warn", T1),
            "hard_limit": _dialog(200, "block", T2),
        }
    )
    assert pushed["org_limit"] == 1000
    assert pushed["action"] == "warn"
    assert pushed["hard_limit"] is False


@pytest.mark.unit
def test_a_flat_org_limit_beside_an_unmarked_hard_limit_is_enforced_as_before():
    pushed = _pushed(
        {"enabled": True, "org_limit": 1000, "hard_limit": _dialog(200, "block", T2)}
    )
    assert pushed["org_limit"] == 1000
    assert pushed["hard_limit"] is True


@pytest.mark.unit
@pytest.mark.parametrize("other", [_dialog(1000, "warn", T2), 1000])
def test_a_marked_hard_limit_is_the_only_organization_budget(other):
    pushed = _pushed(
        {
            "enabled": True,
            "org_limit": other,
            "organization": {"limit": 5000, "action": "warn"},
            "hard_limit": {**_dialog(200, "block", T1), "in_force": True},
        }
    )
    assert pushed["org_limit"] == 200
    assert pushed["action"] == "block"
    assert pushed["hard_limit"] is True
    assert "organization" not in pushed


@pytest.mark.unit
def test_a_marked_hard_limit_of_0_is_no_limit():
    """The dialog says 0 means no limit for this entry."""
    pushed = _pushed(
        {
            "enabled": True,
            "org_limit": _dialog(1000),
            "hard_limit": {**_dialog(0), "in_force": True},
        }
    )
    assert pushed["org_limit"] == 0


@pytest.mark.unit
def test_a_marked_hard_limit_with_no_action_blocks():
    pushed = _pushed(
        {"org_limit": 1000, "hard_limit": {"limit": 200, "in_force": True}}
    )
    assert pushed["org_limit"] == 200
    assert pushed["hard_limit"] is True


@pytest.mark.unit
def test_the_spend_counter_keeps_its_period_when_the_other_budget_takes_over():
    stored = {"org_period": "weekly", "org_limit": _dialog(1000, "warn")}
    saved = {**stored, "hard_limit": {**_dialog(200), "in_force": True}}
    assert effective_budget_periods(stored) == effective_budget_periods(saved)


# --- Alert threshold and throttle rate ----------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "budgets",
    [
        {"org_limit": _dialog(100, "throttle", alert_threshold=50, throttle_rpm=60)},
        {"hard_limit": _dialog(100, "throttle", alert_threshold=50, throttle_rpm=60)},
        {
            "org_limit": _dialog(900, "warn"),
            "hard_limit": _dialog(
                100, "throttle", alert_threshold=50, throttle_rpm=60, in_force=True
            ),
        },
    ],
    ids=["organization", "hard limit alone", "marked hard limit"],
)
def test_the_alert_threshold_and_throttle_rate_reach_the_gateway(budgets):
    pushed = _pushed({"enabled": True, **budgets})
    assert pushed["org_limit"] == 100
    assert pushed["action"] == "throttle"
    assert pushed["throttle_rpm"] == 60
    assert pushed["warn_threshold"] == 0.5


@pytest.mark.unit
def test_the_enforced_budgets_own_values_are_used():
    pushed = _pushed(
        {
            "warn_threshold": 0.9,
            "throttle_rpm": 7,
            "org_limit": _dialog(100, "throttle", alert_threshold=50, throttle_rpm=60),
            "hard_limit": _dialog(5, "throttle", alert_threshold=10, throttle_rpm=2),
        }
    )
    assert pushed["warn_threshold"] == 0.5
    assert pushed["throttle_rpm"] == 60


@pytest.mark.unit
@pytest.mark.parametrize("rate", [0, -5, 0.5, "60", True, None, float("inf")])
@pytest.mark.parametrize("percent", [0, -1, 101, "80", True, None])
def test_unusable_stored_values_never_stop_the_push(rate, percent):
    entry = _dialog(9, "throttle", alert_threshold=percent, throttle_rpm=rate)
    pushed = _pushed({"org_limit": entry})
    assert pushed["org_limit"] == 9
    assert pushed["action"] == "throttle"
    assert "throttle_rpm" not in pushed
    assert "warn_threshold" not in pushed


@pytest.mark.unit
@pytest.mark.parametrize(
    "flat, kept",
    [({}, [0.8]), ({"warn_threshold": 0.9}, [0.9]), ({"warnThreshold": 0.7}, [0.7])],
)
def test_other_levels_keep_warning_where_they_did(flat, kept):
    """The gateway's one warn_threshold is also every other level's default."""
    pushed = _pushed(
        {
            **flat,
            "org_limit": _dialog(100, alert_threshold=50),
            "teams": {"core": {"limit": 10}},
            "keys": {"ci": {"limit": 5, "alert_thresholds": [0.25]}},
        }
    )
    assert pushed["warn_threshold"] == 0.5
    assert pushed["teams"]["core"]["alert_thresholds"] == kept
    assert pushed["keys"]["ci"]["alert_thresholds"] == [0.25]


# --- Through the API ----------------------------------------------------------


@pytest.fixture
def push():
    with patch("agentcc.views.gateway.push_org_config", return_value=True) as pushed:
        yield pushed


def _store(user, **budgets):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True, budgets=budgets
    )


def _active(user):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )


def _set(client, level, config):
    response = client.post(
        SET_BUDGET, {"level": level, "config": config}, format="json"
    )
    assert response.status_code == 200, response.json()


@pytest.mark.integration
@pytest.mark.api
def test_the_budget_saved_last_is_enforced_whatever_the_browser_clock_says(
    auth_client, user, push
):
    _store(user, enabled=True, org_limit=_dialog(1000, "warn", T2))

    _set(auth_client, "hard_limit", _dialog(200, "block", T1))
    stored = _active(user).budgets
    assert stored["hard_limit"]["in_force"] is True
    assert _pushed(stored)["org_limit"] == 200
    assert _pushed(stored)["hard_limit"] is True
    validate_org_config(_active(user))

    _set(auth_client, "org_limit", _dialog(900, "warn", T1))
    stored = _active(user).budgets
    assert stored["org_limit"]["in_force"] is True
    assert "in_force" not in stored["hard_limit"]
    assert _pushed(stored)["org_limit"] == 900
    assert _pushed(stored)["hard_limit"] is False

    # The mark is in what the page reads.
    read = auth_client.get("/agentcc/org-configs/active/").json()["result"]
    assert read["budgets"]["org_limit"]["in_force"] is True


@pytest.mark.integration
@pytest.mark.api
def test_removing_the_enforced_budget_puts_the_other_one_in_force(
    auth_client, user, push
):
    _store(user, enabled=True, org_limit=_dialog(1000, "warn"))
    _set(auth_client, "hard_limit", _dialog(200, "block"))
    response = auth_client.post(REMOVE_BUDGET, {"level": "hard_limit"}, format="json")
    assert response.status_code == 200, response.json()
    pushed = _pushed(_active(user).budgets)
    assert pushed["org_limit"] == 1000
    assert pushed["hard_limit"] is False


@pytest.mark.integration
@pytest.mark.api
def test_another_budget_change_leaves_the_enforced_one(auth_client, user, push):
    """Budgets an older version stored stay as they were until one is saved."""
    before = {
        "enabled": True,
        "org_limit": _dialog(1000, "warn", T1),
        "hard_limit": _dialog(200, "block", T2),
    }
    _store(user, **before)
    response = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"budgets": {"teams": {"core": {"limit": 5}}}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    pushed = _pushed(_active(user).budgets)
    assert pushed["org_limit"] == 1000
    assert pushed["hard_limit"] is False
