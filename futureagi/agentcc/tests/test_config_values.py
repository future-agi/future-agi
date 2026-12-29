"""A save is refused for a value that cannot be right, by every way of saving, and only
for one that the gateway reads: what works, or does nothing, is saved as before."""

import json
from types import SimpleNamespace

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_values import BadConfigValue, reject_changed_bad_values
from agentcc.services.org_config_writer import write_config_version_with

HOOK = {"name": "ops", "type": "webhook", "url": "https://hooks.example/a"}
LOG = {"name": "dock", "type": "log"}
OTHER_LOG = {**LOG, "headers": {"x-team": "b"}}
NO_URL = {"name": "ops", "type": "webhook", "url": ""}


def _config(**sections):
    return SimpleNamespace(**sections)


def _prices(field, price):
    return {"overrides": {"m": {"pricing": {field: price}}}}


def _custom(field, price, enabled=True):
    return {"enabled": enabled, "custom_pricing": {"m": {field: price}}}


def _alerting(channels, enabled=True):
    return {"enabled": enabled, "channels": channels}


@pytest.mark.parametrize(
    ("section", "value", "path"),
    [
        ("model_database", _prices("input_per_token", -0.002), "pricing.input_per"),
        ("model_database", _prices("output_per_token", "-1"), "pricing.output_per"),
        ("cost_tracking", _custom("input_per_mtok", -1), "m.input"),
        (
            "cost_tracking",
            {"enabled": True, "customPricing": {"m": {"outputPerMtok": -1}}},
            "m.output",
        ),
        ("alerting", _alerting([LOG, NO_URL]), "channels[1].url"),
        ("alerting", _alerting({"ops": {"type": "slack"}}), "channels.ops.url"),
        ("alerting", _alerting([LOG, HOOK, OTHER_LOG]), "channels[2].name"),
        ("alerting", _alerting({"a": LOG, "b": OTHER_LOG}), "channels.b.name"),
    ],
)
def test_it_is_refused_once_and_kept_when_stored(section, value, path):
    config = _config(**{section: value})
    for stored in (None, _config(**{section: {}})):
        with pytest.raises(BadConfigValue) as refused:
            reject_changed_bad_values(config, stored)
        assert path in refused.value.param

    reject_changed_bad_values(config, config)


@pytest.mark.parametrize(
    "sections",
    [
        {},
        {"model_database": _prices("input_per_token", 0)},
        {"model_database": {"overrides": {"m": {}, "n": None}}},
        {"model_database": _prices("input_per_token", None)},
        {"cost_tracking": _custom("input_per_mtok", 0)},
        {"guardrails": {"timeout_ms": 0}},
        {"guardrails": {"timeout_ms": ""}},
        {"alerting": _alerting([HOOK, LOG, None])},
        {"alerting": _alerting({"dock": {"type": "log"}, "ops": HOOK})},
        {"alerting": _alerting([{**NO_URL, "enabled": False}])},
        {"alerting": _alerting([LOG, {**OTHER_LOG, "enabled": False}])},
        {"alerting": None},
        # The gateway takes a limit below zero like none, and any other as it stands.
        {"guardrails": {"timeout_ms": -5}},
        {"guardrails": {"timeout_ms": 90000}},
        # An alert goes once to a channel that stands there twice.
        {"alerting": _alerting([HOOK, HOOK])},
        # The gateway reads none of these.
        {"model_database": _prices("batch_input_per_token", -1)},
        {"cost_tracking": _custom("input_per_mtok", -1, enabled=False)},
        {"cost_tracking": {"custom_pricing": {"m": {"input_per_mtok": -1}}}},
        {"alerting": _alerting([NO_URL, LOG, OTHER_LOG], enabled=False)},
        {"alerting": {"channels": [NO_URL]}},
    ],
)
def test_ordinary_values_are_taken(sections):
    reject_changed_bad_values(_config(**sections), None)


@pytest.mark.parametrize(
    ("section", "stored"),
    [
        ("alerting", _alerting([NO_URL], enabled=False)),
        ("alerting", _alerting([LOG, OTHER_LOG], enabled=False)),
        ("cost_tracking", _custom("input_per_mtok", -1, enabled=False)),
    ],
)
def test_switching_its_part_on_brings_a_stored_one_in(section, stored):
    before = _config(**{section: stored})
    reject_changed_bad_values(before, before)
    with pytest.raises(BadConfigValue):
        reject_changed_bad_values(
            _config(**{section: {**stored, "enabled": True}}), before
        )


def test_a_channel_goes_by_its_own_name_and_not_by_its_key():
    """As the push reads it. The page turns a map into a list, and changes nothing."""
    channel = {**NO_URL, "name": "dock"}
    stored = _config(alerting=_alerting({"a": channel}))
    reject_changed_bad_values(_config(alerting=_alerting([channel])), stored)


def test_a_stored_one_does_not_let_another_in():
    stored = _config(
        model_database=_prices("input_per_token", -1),
        alerting=_alerting([LOG, OTHER_LOG]),
    )
    third = {**LOG, "headers": {"x-team": "c"}}
    for change in (
        {"model_database": _prices("input_per_token", -2)},
        {"alerting": _alerting([LOG, OTHER_LOG, third])},
        {"alerting": _alerting([LOG, NO_URL])},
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
                'The price of "m" in Model database is below zero.',
            ),
            (
                {"cost_tracking": _custom("input_per_mtok", -1)},
                'The price of "m" in Budgets > Custom pricing is below zero.',
            ),
            (
                {"alerting": _alerting([NO_URL])},
                'Give the alert channel "ops" a URL, or remove it.',
            ),
            (
                {"alerting": _alerting([LOG, OTHER_LOG])},
                'Two alert channels have the name "dock"',
            ),
        ):
            answer = auth_client.post(url, sections, format="json")
            assert answer.status_code == 400, answer.content
            assert path in json.dumps(answer.json(), ensure_ascii=False).replace(
                '\\"', '"'
            )
        assert not AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).exists()

    @WAYS
    def test_what_works_or_does_nothing_is_saved_as_before(
        self, auth_client, organization, url
    ):
        for section, value in (
            ("guardrails", {"timeout_ms": 50}),
            ("guardrails", {"timeout_ms": 90000}),
            ("guardrails", {"timeout_ms": 120000}),
            ("guardrails", {"timeout_ms": -1}),
            ("alerting", _alerting([LOG, NO_URL], enabled=False)),
            ("alerting", _alerting([LOG, LOG])),
            ("cost_tracking", _custom("input_per_mtok", -1, enabled=False)),
            ("model_database", _prices("batch_input_per_token", -1)),
        ):
            answer = auth_client.post(url, {section: value}, format="json")
            assert answer.status_code in (200, 201), (section, value, answer.content)
            active = AgentccOrgConfig.no_workspace_objects.get(
                organization=organization, is_active=True
            )
            stored = getattr(active, section)
            assert {key: stored[key] for key in value} == value

    @WAYS
    def test_two_channels_with_one_secret_address_are_the_same(
        self, auth_client, organization, url
    ):
        """Each is encrypted for itself, so what is stored differs."""
        slack = {
            "name": "ops",
            "type": "slack",
            "url": "https://hooks.slack.com/services/T000/B000/made-up",
        }
        answer = auth_client.post(
            url, {"alerting": _alerting([slack, slack])}, format="json"
        )
        assert answer.status_code in (200, 201), answer.content

    @pytest.mark.parametrize("switch", [{}, {"enabled": None}], ids=["none", "null"])
    @WAYS
    def test_a_stored_price_without_a_switch_does_not_hold_up_another_change(
        self, auth_client, organization, url, switch
    ):
        """Every way of saving adds ``enabled: true`` to its copy of the section."""
        stored = {**switch, "custom_pricing": {"m": {"input_per_mtok": -1}}}
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            cost_tracking=stored,
        )
        other = {"rate_limiting": {"enabled": True, "global_rpm": 60}}
        if url.endswith("org-configs/"):
            other["cost_tracking"] = stored
        answer = auth_client.post(url, other, format="json")
        assert answer.status_code in (200, 201), answer.content

        # Another price below zero is still refused.
        worse = {"cost_tracking": _custom("input_per_mtok", -2)}
        assert auth_client.post(url, worse, format="json").status_code == 400

    def test_a_switch_that_was_sent_as_null_holds_up_no_later_save(
        self, auth_client, organization
    ):
        url = "/agentcc/gateways/default/update-config/"
        prices = {"m": {"input_per_mtok": -1}}
        for sections in (
            {"cost_tracking": {"enabled": None, "custom_pricing": prices}},
            {"rate_limiting": {"enabled": True, "global_rpm": 60}},
        ):
            answer = auth_client.post(url, sections, format="json")
            assert answer.status_code == 200, answer.content

    def test_nor_does_a_missing_one_in_the_writer_behind_the_other_calls(
        self, organization, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            cost_tracking={"custom_pricing": {"m": {"input_per_mtok": -1}}},
        )

        def change(config):
            config.rate_limiting = {"enabled": True, "global_rpm": 60}

        write_config_version_with(
            organization,
            change,
            description="a rate limit",
            user=user,
            push=lambda _saved: True,
            ledger_status="unknown",
        )
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True
        )
        assert active.version == 2

    def test_a_stored_one_does_not_hold_up_another_change(
        self, auth_client, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            model_database=_prices("input_per_token", -1),
            alerting=_alerting([NO_URL, LOG, OTHER_LOG]),
        )
        answer = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"tool_policy": {"enabled": True}},
            format="json",
        )
        assert answer.status_code == 200, answer.content


def test_live_pagerduty_channel_requires_routing_key():
    channel = {
        "name": "pd",
        "type": "pagerduty",
        "url": "https://events.pagerduty.com/v2/enqueue",
    }
    with pytest.raises(BadConfigValue) as refused:
        reject_changed_bad_values(_config(alerting=_alerting([channel])), None)
    assert refused.value.param.endswith(".routing_key")


def test_live_pagerduty_channel_with_routing_key_is_valid():
    channel = {
        "name": "pd",
        "type": "pagerduty",
        "url": "https://events.pagerduty.com/v2/enqueue",
        "routing_key": "routing-key",
    }
    reject_changed_bad_values(_config(alerting=_alerting([channel])), None)
