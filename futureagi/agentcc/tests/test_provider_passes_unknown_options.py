"""The setting by which a provider gets every picture and sound option."""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccProviderCredential
from agentcc.serializers.provider_credential import (
    extra_config_type_error,
    passes_unknown_options,
)
from agentcc.services import config_push
from agentcc.services.provider_secret_policy import public_provider_settings

RAW = {
    "base_url": "https://example.com",
    "api_format": "openai",
    "models": ["m"],
    "enabled": True,
}


@pytest.mark.parametrize("name", ["pass_unknown_options", "passUnknownOptions"])
def test_the_setting_goes_to_the_gateway(name):
    saved = config_push._normalize_provider_extra_config("own", {name: True})
    entry = config_push._provider_entry("own", {**saved, **RAW})
    assert entry.pop("pass_unknown_options") is True
    assert entry == config_push._provider_entry("own", RAW)


def test_a_provider_without_the_setting_is_sent_as_before():
    """A gateway of the release before refuses a push that names a field it lacks."""
    assert "pass_unknown_options" not in config_push._provider_entry("own", RAW)


@pytest.mark.parametrize(
    ("extra_config", "passes"),
    [
        ({"pass_unknown_options": True}, True),
        ({"passUnknownOptions": True}, True),
        ({"pass_unknown_options": False, "passUnknownOptions": True}, False),
        ({"pass_unknown_options": False}, False),
        ({"pass_unknown_options": None}, False),
        ({"pass_unknown_options": [1]}, False),
        ({"weight": 2}, False),
        (None, False),
    ],
)
def test_the_page_is_told_what_the_gateway_does(extra_config, passes):
    assert passes_unknown_options(extra_config) is passes


def test_a_value_of_another_type_is_refused():
    assert "pass_unknown_options" in extra_config_type_error(
        {"pass_unknown_options": [1]}
    )


def test_a_member_can_read_the_setting():
    assert public_provider_settings({"pass_unknown_options": True, "notes": "x"}) == {
        "pass_unknown_options": True
    }


@pytest.mark.integration
@pytest.mark.api
def test_a_save_turns_it_on_and_off_and_the_read_says_so(auth_client, organization):
    """What the page sends, what is stored and what it reads back."""
    config = {
        "base_url": "https://proxy.example.com",
        "api_format": "openai",
        "models": ["m"],
    }
    rows = AgentccProviderCredential.no_workspace_objects.filter(
        organization=organization, provider_name="own-proxy"
    )

    def save(**settings):
        response = auth_client.post(
            "/agentcc/gateways/default/update-provider/",
            {"name": "own-proxy", "config": {**config, **settings}},
            format="json",
        )
        read = auth_client.get("/agentcc/gateways/default/config/")
        return response.status_code, read.data["result"]["providers"].get("own-proxy")

    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ):
        status, shown = save(api_key="fixture", pass_unknown_options=True)
        assert (status, shown["pass_unknown_options"]) == (200, True)
        assert rows.get().extra_config["pass_unknown_options"] is True
        status, shown = save(pass_unknown_options=[1])
        assert (status, shown["pass_unknown_options"]) == (400, True)
        status, shown = save()
        assert status == 200
        assert "pass_unknown_options" not in shown
        assert "pass_unknown_options" not in rows.get().extra_config
