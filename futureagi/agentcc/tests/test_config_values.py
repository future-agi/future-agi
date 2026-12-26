"""A save is refused for a value that can only be a mistake, by every way of saving.

A price below zero, a check's time limit below zero and an alert channel that has no
address or the name of another one were saved as "applied" and did harm without a word.
"""

from types import SimpleNamespace

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_values import BadConfigValue, reject_changed_bad_values

HOOK = {"name": "ops", "type": "webhook", "url": "https://hooks.example/a"}
LOG = {"name": "dock", "type": "log"}
NO_URL = {"name": "ops", "type": "webhook", "url": ""}


def _config(**sections):
    return SimpleNamespace(**sections)


def _prices(field, price):
    return {"overrides": {"m": {"pricing": {field: price}}}}


@pytest.mark.parametrize(
    ("section", "value", "path"),
    [
        ("model_database", _prices("input_per_token", -0.002), "pricing.input_per"),
        ("model_database", _prices("output_per_token", "-1"), "pricing.output_per"),
        ("cost_tracking", {"custom_pricing": {"m": {"input_per_mtok": -1}}}, "m.input"),
        ("cost_tracking", {"customPricing": {"m": {"outputPerMtok": -1}}}, "m.output"),
        ("guardrails", {"timeout_ms": -5}, "guardrails.timeout_ms"),
        ("alerting", {"channels": [LOG, NO_URL]}, "channels[1].url"),
        ("alerting", {"channels": {"ops": {"type": "slack"}}}, "channels.ops.url"),
        ("alerting", {"channels": [LOG, HOOK, LOG]}, "channels[2].name"),
    ],
)
def test_it_is_refused_once_and_kept_when_stored(section, value, path):
    config = _config(**{section: value})
    for stored in (None, _config(**{section: {}})):
        with pytest.raises(BadConfigValue) as refused:
            reject_changed_bad_values(config, stored)
        assert path in refused.value.param
        assert str(refused.value).startswith(refused.value.param)

    reject_changed_bad_values(config, config)


@pytest.mark.parametrize(
    "sections",
    [
        {},
        {"model_database": _prices("input_per_token", 0)},
        {"model_database": {"overrides": {"m": {}, "n": None}}},
        {"model_database": _prices("input_per_token", None)},
        {"cost_tracking": {"custom_pricing": {"m": {"input_per_mtok": 0}}}},
        {"guardrails": {"timeout_ms": 0}},
        {"guardrails": {"timeout_ms": ""}},
        {"alerting": {"channels": [HOOK, LOG, None]}},
        {"alerting": {"channels": {"dock": {"type": "log"}, "ops": HOOK}}},
        {"alerting": {"channels": [{**NO_URL, "enabled": False}]}},
        {"alerting": {"channels": [LOG, {**LOG, "enabled": False}]}},
        {"alerting": None},
    ],
)
def test_ordinary_values_are_taken(sections):
    reject_changed_bad_values(_config(**sections), None)


def test_a_stored_one_does_not_let_another_in():
    stored = _config(
        model_database=_prices("input_per_token", -1), alerting={"channels": [LOG, LOG]}
    )
    for change in (
        {"model_database": _prices("input_per_token", -2)},
        {"alerting": {"channels": [LOG, LOG, LOG]}},
        {"alerting": {"channels": [LOG, NO_URL]}},
    ):
        with pytest.raises(BadConfigValue):
            reject_changed_bad_values(_config(**change), stored)


@pytest.mark.django_db
class TestSaving:
    WAYS = pytest.mark.parametrize(
        "url", ["/agentcc/gateways/default/update-config/", "/agentcc/org-configs/"]
    )

    @WAYS
    def test_the_answer_names_the_field_and_nothing_is_stored(
        self, auth_client, organization, url
    ):
        for sections, path in (
            (
                {"model_database": _prices("input_per_token", -0.002)},
                "model_database.overrides.m.pricing.input_per_token",
            ),
            ({"alerting": {"channels": [NO_URL]}}, "alerting.channels[0].url"),
        ):
            answer = auth_client.post(url, sections, format="json")
            assert answer.status_code == 400, answer.content
            assert path in answer.content.decode()
        assert not AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).exists()

    def test_a_stored_one_does_not_hold_up_another_change(
        self, auth_client, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            model_database=_prices("input_per_token", -1),
            alerting={"enabled": True, "channels": [NO_URL, LOG, LOG]},
        )
        answer = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"tool_policy": {"enabled": True}},
            format="json",
        )
        assert answer.status_code == 200, answer.content
