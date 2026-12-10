"""Email alert writes only take text for a saved password or API key."""

import pytest
from rest_framework.exceptions import ValidationError

from agentcc.serializers.email_alert import AgentccEmailAlertWriteSerializer


@pytest.mark.parametrize("key", ["password", "api_key"])
@pytest.mark.parametrize("bad", [None, 0, True, ["x"], {"a": "b"}])
def test_non_string_credential_is_refused(key, bad):
    with pytest.raises(ValidationError) as caught:
        AgentccEmailAlertWriteSerializer().validate_provider_config(
            {"host": "smtp.example.test", key: bad}
        )

    assert f"{key} must be a string" in str(caught.value.detail[0])


def test_string_credentials_and_other_settings_are_accepted():
    config = {"host": "smtp.example.test", "password": "synthetic", "port": 587}

    assert (
        AgentccEmailAlertWriteSerializer().validate_provider_config(config) == config
    )


def test_config_without_credentials_is_accepted():
    config = {"host": "smtp.example.test"}

    assert (
        AgentccEmailAlertWriteSerializer().validate_provider_config(config) == config
    )
