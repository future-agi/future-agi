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
from agentcc.services.org_budget import effective_org_budget, settle_org_budget
from agentcc.services.org_config_writer import write_config_version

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


@pytest.mark.unit
@pytest.mark.parametrize(
    ("beside", "action", "rate"),
    [
        ({"hard_limit": _dialog(50, "block")}, "block", None),
        ({"hard_limit": {"limit": 50}}, "block", None),
        ({"hard_limit": {"limit": 50, "hard": False}}, "warn", None),
        ({"hard_limit": _dialog(50, "throttle", throttle_rpm=60)}, "throttle", 60),
        ({"organization": {"limit": 50, "action": "block"}}, "block", None),
        ({"organization": {"limit": 50, "hard": True}}, "block", None),
        (
            {
                "organization": {"limit": 50, "hard": False},
                "hard_limit": _dialog(50, "block"),
            },
            "block",
            None,
        ),
        (
            {
                "organization": {"limit": 50, "action": "warn"},
                "hard_limit": _dialog(50, "block"),
            },
            "warn",
            None,
        ),
    ],
    ids=[
        "hard limit",
        "hard limit without action",
        "soft",
        "throttle",
        "organization",
        "organization by its flag",
        "a flag beside a hard limit",
        "an action beside a hard limit",
    ],
)
def test_an_organization_budget_without_an_action_takes_the_one_it_replaces(
    beside, action, rate
):
    """Only the API sends one so. A limit that blocked goes on blocking."""
    pushed = _pushed({"org_limit": {"limit": 100, "in_force": True}, **beside})
    assert pushed["org_limit"] == 100
    assert pushed["action"] == action
    assert pushed["hard_limit"] is (action == "block")
    assert pushed.get("throttle_rpm") == rate


ORG, HARD, API = "org_limit", "hard_limit", "organization"
OLD = {ORG: {"limit": 1000}, HARD: {"limit": 50, "action": "block"}}


@pytest.mark.unit
@pytest.mark.parametrize("was", [None, ORG, HARD])
@pytest.mark.parametrize(
    ("save", "changed", "marked"),
    [
        # Set Budget: the one it saves, with the same or another value.
        ({"set_level": ORG}, {}, lambda was: ORG),
        ({"set_level": HARD}, {}, lambda was: HARD),
        ({"set_level": HARD}, {HARD: {"limit": 7, "action": "warn"}}, lambda was: HARD),
        ({"set_level": API}, {API: {"limit": 7}}, lambda was: None),
        ({"set_level": HARD}, {ORG: None}, lambda was: None),
        # A patch: the marked one stays unless it names or takes away another.
        ({"sent": {"teams": {}}}, {}, lambda was: was),
        ({"sent": {ORG: 1}}, {}, lambda was: was if was == ORG else None),
        ({"sent": {HARD: 1}}, {}, lambda was: was if was == HARD else None),
        ({"sent": {API: 1}}, {API: {"limit": 7}}, lambda was: None),
        ({"sent": {ORG: 1, HARD: 1}}, {}, lambda was: was),
        (
            {"sent": {ORG: 1, HARD: 1}},
            {ORG: {"limit": 9}, HARD: {"limit": 7, "action": "block"}},
            lambda was: None,
        ),
        ({"sent": {HARD: None}}, {HARD: None}, lambda was: was if was == ORG else None),
        ({"sent": {HARD: True}}, {HARD: True}, lambda was: was if was == ORG else None),
        # A whole version: the marked one stays unless another one changed.
        ({}, {}, lambda was: was),
        ({}, {ORG: 9}, lambda was: None),
        (
            {},
            {HARD: {"limit": 7, "action": "warn"}},
            lambda was: was if was == HARD else None,
        ),
    ],
)
def test_which_budget_a_save_leaves_in_force(was, save, changed, marked):
    before = {
        level: {**entry, "in_force": True} if level == was else entry
        for level, entry in OLD.items()
    }
    after = {**OLD, **changed}
    after = {level: entry for level, entry in after.items() if entry is not None}

    settled = settle_org_budget(after, before, **save)

    wanted = marked(was)
    in_force = [
        level
        for level, entry in settled.items()
        if isinstance(entry, dict) and entry.get("in_force")
    ]
    assert in_force == ([wanted] if wanted else [])


@pytest.mark.unit
@pytest.mark.parametrize("own", [{"action": "warn"}, {"hard": False}])
def test_an_action_of_its_own_counts(own):
    pushed = _pushed(
        {
            "org_limit": {"limit": 100, "in_force": True, **own},
            "hard_limit": _dialog(50, "block"),
        }
    )
    assert pushed["org_limit"] == 100
    assert pushed["hard_limit"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("stored", "level", "period"),
    [
        ({"org_limit": {"limit": 9, "period": "daily"}}, "hard_limit", "daily"),
        (
            {"org_period": "weekly", "org_limit": {"limit": 9, "period": "daily"}},
            "hard_limit",
            "daily",
        ),
        ({"organization": {"limit": 9, "period": "daily"}}, "hard_limit", "daily"),
        (
            {"org_period": "weekly", "organization": {"limit": 9, "period": "daily"}},
            "hard_limit",
            "weekly",
        ),
        ({"hard_limit": _dialog(9, period="weekly")}, "org_limit", "weekly"),
        ({"org_limit": 9}, "hard_limit", "monthly"),
    ],
)
def test_the_period_in_force_does_not_change_with_a_save_without_one(
    stored, level, period
):
    saved = {**stored, level: {**_dialog(200), "in_force": True}}
    assert effective_budget_periods(stored) == {("org", ""): period}
    assert effective_budget_periods(saved) == {("org", ""): period}


@pytest.mark.unit
def test_a_period_of_its_own_counts():
    saved = {
        "org_limit": {"limit": 9, "period": "daily"},
        "hard_limit": {**_dialog(200), "period": "total", "in_force": True},
    }
    assert effective_budget_periods(saved) == {("org", ""): "total"}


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


UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"


def _update(client, budgets):
    response = client.post(UPDATE_CONFIG, {"budgets": budgets}, format="json")
    assert response.status_code == 200, response.json()


@pytest.mark.integration
@pytest.mark.api
def test_a_budget_set_without_an_action_beside_a_hard_limit_still_blocks(
    auth_client, user, push
):
    _store(user, enabled=True, hard_limit=_dialog(50, "block"))
    _set(auth_client, "org_limit", {"limit": 100})
    pushed = _pushed(_active(user).budgets)
    assert (pushed["org_limit"], pushed["hard_limit"]) == (100, True)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("level", ["org_limit", "hard_limit"])
@pytest.mark.parametrize(
    "between",
    [_dialog(0), _dialog(5000), _dialog(5000, "warn"), {"limit": 5000}],
    ids=["0", "higher", "warn", "no action"],
)
def test_the_same_budget_set_again_is_the_later_one(
    auth_client, user, push, level, between
):
    """A script sets the same values each time, without a time of saving."""
    other = {"org_limit": "hard_limit", "hard_limit": "org_limit"}[level]
    same = {"limit": 100, "on_exceed": "block"}
    _set(auth_client, level, same)
    _set(auth_client, other, between)
    assert _pushed(_active(user).budgets)["org_limit"] == between["limit"]

    _set(auth_client, level, same)

    stored = _active(user).budgets
    assert stored[level]["in_force"] is True
    assert "in_force" not in stored[other]
    pushed = _pushed(stored)
    assert (pushed["org_limit"], pushed["hard_limit"]) == (100, True)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("limit", [20, 1000, 5000])
@pytest.mark.parametrize("shape", ["flat", "entry"])
def test_an_organization_limit_changed_by_another_route_is_the_later_one(
    auth_client, user, push, limit, shape
):
    _store(user, enabled=True, org_limit=_dialog(1000, "warn"))
    _set(auth_client, "hard_limit", _dialog(50, "block"))
    assert _pushed(_active(user).budgets)["org_limit"] == 50

    _update(auth_client, {"org_limit": limit if shape == "flat" else {"limit": limit}})

    stored = _active(user).budgets
    assert "in_force" not in stored["hard_limit"]
    pushed = _pushed(stored)
    assert pushed["org_limit"] == limit
    # Sent as a number it has no action, and the Hard limit's counts, as before.
    assert pushed["hard_limit"] is (shape == "flat")


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "budgets",
    [
        {"teams": {"core": {"limit": 5}}},
        {"enabled": True, "default_period": "weekly"},
        {"org_limit": {"limit": 1000}, "hard_limit": {"limit": 50}},
        {"hard_limit": {"limit": 30}},
    ],
    ids=["another level", "no budget", "both as they are", "the hard limit itself"],
)
def test_the_hard_limit_stays_in_force_when_no_other_organization_budget_changes(
    auth_client, user, push, budgets
):
    _store(user, enabled=True, org_limit=_dialog(1000, "warn"))
    _set(auth_client, "hard_limit", _dialog(50, "block"))
    _update(auth_client, budgets)
    pushed = _pushed(_active(user).budgets)
    assert pushed["org_limit"] == budgets.get("hard_limit", {}).get("limit", 50)
    assert pushed["hard_limit"] is True


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(("limit", "enforced"), [(1000, 50), (20, 20)])
def test_a_whole_new_version_follows_the_same_rule(
    auth_client, user, push, limit, enforced
):
    """Org config sends every section, and an older client without the mark."""
    _store(user, enabled=True, org_limit=_dialog(1000, "warn"))
    _set(auth_client, "hard_limit", _dialog(50, "block"))
    budgets = {
        "enabled": True,
        "org_limit": _dialog(limit, "warn"),
        "hard_limit": _dialog(50, "block"),
    }
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        response = auth_client.post(
            "/agentcc/org-configs/", {"budgets": budgets}, format="json"
        )
    assert response.status_code in (200, 201), response.json()
    assert _pushed(_active(user).budgets)["org_limit"] == enforced


@pytest.mark.integration
@pytest.mark.api
def test_the_shared_writer_follows_the_same_rule(auth_client, user, push):
    _store(user, enabled=True, org_limit=_dialog(1000, "warn"))
    _set(auth_client, "hard_limit", _dialog(50, "block"))
    # Also with the value that it has.
    write_config_version(
        user.organization,
        {"budgets": {"org_limit": {"limit": 1000}}},
        push=lambda _config: True,
    )
    assert _pushed(_active(user).budgets)["org_limit"] == 1000


@pytest.mark.integration
@pytest.mark.api
def test_a_later_action_or_period_of_the_section_is_not_lost(auth_client, user, push):
    _store(user, enabled=True, organization={"limit": 70, "hard": False})
    _set(auth_client, "org_limit", {"limit": 100})
    assert _pushed(_active(user).budgets)["hard_limit"] is False
    _update(auth_client, {"action": "block"})
    assert _pushed(_active(user).budgets)["hard_limit"] is True

    _set(
        auth_client, "hard_limit", {"limit": 45, "period": "weekly", "action": "block"}
    )
    assert _pushed(_active(user).budgets)["org_period"] == "weekly"
    _update(auth_client, {"org_period": "daily"})
    assert _pushed(_active(user).budgets)["org_period"] == "daily"


@pytest.mark.integration
@pytest.mark.api
def test_a_flat_switch_counts_before_the_flag_of_an_older_entry(
    auth_client, user, push
):
    _store(
        user,
        enabled=True,
        org_limit=1000,
        hard_limit=True,
        organization={"limit": 70, "hard": False},
    )
    _set(auth_client, "org_limit", {"limit": 100})
    pushed = _pushed(_active(user).budgets)
    assert (pushed["org_limit"], pushed["hard_limit"]) == (100, True)


@pytest.mark.integration
@pytest.mark.api
def test_a_hard_limit_without_an_action_never_stops_a_later_save(
    auth_client, user, push
):
    """Without its mark the entry has to name what it does, or it is refused."""
    _store(user, enabled=True, org_limit=1000)
    _set(auth_client, "hard_limit", {"limit": 45})
    _update(auth_client, {"org_limit": 20})
    pushed = _pushed(_active(user).budgets)
    assert (pushed["org_limit"], pushed["hard_limit"]) == (20, True)


@pytest.mark.integration
@pytest.mark.api
def test_the_answer_names_the_period_that_the_limit_counts_over(
    auth_client, user, push
):
    _store(user, enabled=True, hard_limit=_dialog(50, period="weekly"))

    def period(level, config):
        body = {"level": level, "config": config}
        return auth_client.post(SET_BUDGET, body, format="json").json()["result"][
            "period"
        ]

    assert period("org_limit", {"limit": 200}) == "weekly"
    assert period("org_limit", {"limit": 200, "period": "daily"}) == "daily"
    assert period("hard_limit", {"limit": 50, "on_exceed": "block"}) == "daily"


@pytest.mark.integration
@pytest.mark.api
def test_a_mark_in_a_patch_marks_nothing(auth_client, user, push):
    _store(user, enabled=True, org_limit=_dialog(1000), hard_limit=_dialog(50))
    _update(auth_client, {"hard_limit": {"in_force": True}})
    stored = _active(user).budgets
    assert "in_force" not in stored["hard_limit"]
    assert _pushed(stored)["org_limit"] == 1000


@pytest.mark.unit
def test_effective_org_budget_reports_enforced_level_period_action_and_rpm():
    assert (
        effective_org_budget({"enabled": True, "teams": {"eng": {"limit": 10}}}) is None
    )

    assert effective_org_budget(
        {
            "enabled": True,
            "org_period": "weekly",
            "org_limit": _dialog(1000, "warn", T1),
            "hard_limit": {
                **_dialog(200, "throttle", T2, throttle_rpm=45),
                "in_force": True,
            },
        }
    ) == {
        "level": "hard_limit",
        "limit": 200.0,
        "period": "weekly",
        "action": "throttle",
        "throttle_rpm": 45,
    }

    assert effective_org_budget(
        {
            "enabled": True,
            "org_limit": {"limit": 100, "in_force": True},
            "hard_limit": {"limit": 50},
        }
    ) == {
        "level": "org_limit",
        "limit": 100.0,
        "period": "monthly",
        "action": "block",
    }


@pytest.mark.integration
def test_org_config_serializer_effective_org_budget_deduplicated_nullable_single_call(
    user, monkeypatch
):
    from agentcc.serializers import org_config as org_config_serializers
    from agentcc.serializers.org_config import (
        AgentccOrgConfigSerializer,
        EffectiveOrgBudgetSerializer,
    )

    assert AgentccOrgConfigSerializer.Meta.fields.count("effective_org_budget") == 1
    swagger_meta = getattr(
        AgentccOrgConfigSerializer.get_effective_org_budget,
        "_swagger_serializer",
        None,
    )
    assert isinstance(swagger_meta, EffectiveOrgBudgetSerializer)
    assert swagger_meta.allow_null is True

    calls: list[object] = []
    real_fn = org_config_serializers.effective_org_budget

    def spy_effective_org_budget(budgets):
        calls.append(budgets)
        return real_fn(budgets)

    monkeypatch.setattr(
        org_config_serializers, "effective_org_budget", spy_effective_org_budget
    )

    empty_cfg = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        budgets={"enabled": True, "teams": {"eng": {"limit": 10}}},
    )
    empty_data = AgentccOrgConfigSerializer(empty_cfg).data
    assert empty_data["effective_org_budget"] is None
    assert len(calls) == 1

    calls.clear()
    active_cfg = AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=2,
        is_active=False,
        budgets={
            "enabled": True,
            "org_period": "weekly",
            "hard_limit": {
                **_dialog(200, "throttle", T2, throttle_rpm=45),
                "in_force": True,
            },
        },
    )
    active_data = AgentccOrgConfigSerializer(active_cfg).data
    assert active_data["effective_org_budget"] == {
        "level": "hard_limit",
        "limit": 200.0,
        "period": "weekly",
        "action": "throttle",
        "throttle_rpm": 45,
    }
    assert len(calls) == 1
