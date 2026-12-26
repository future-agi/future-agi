"""A provider setting that the gateway of the release before cannot read is not sent."""

import pytest

from agentcc.contracts.gateway_admin import ProviderConfig
from agentcc.services import config_push

RAW = {
    "base_url": "https://example.com",
    "api_format": "openai",
    "models": ["m"],
    "enabled": True,
}


@pytest.mark.parametrize("name", ["pass_unknown_options", "passUnknownOptions"])
def test_a_setting_of_the_next_release_is_held_back(name):
    """One unknown field makes that gateway refuse the organization's push."""
    saved = config_push._normalize_provider_extra_config("own", {name: True})
    entry = config_push._provider_entry("own", {**saved, **RAW})
    assert entry == config_push._provider_entry("own", RAW)
    assert "pass_unknown_options" not in entry


def test_what_is_held_back_is_in_the_contract():
    """So that the entry goes away with the release that sends it."""
    assert set(ProviderConfig.model_fields) >= config_push._NOT_SENT_YET
