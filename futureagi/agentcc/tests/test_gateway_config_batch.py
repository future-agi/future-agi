from unittest.mock import MagicMock, patch

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.api]

URL = "/agentcc/gateways/default/config/"


def _gateway(health=None, config=None):
    client = MagicMock()
    client.health_check.return_value = health if health is not None else {}
    client.get_config.return_value = config if config is not None else {}
    return patch("agentcc.views.gateway.get_gateway_client", return_value=client)


def test_config_read_passes_through_gateway_batch_settings(auth_client):
    with _gateway(
        config={
            "batch": {
                "storage": "memory",
                "default_max_concurrency": 10,
                "max_body_bytes": 10485760,
                "result_retention_s": 3600,
                "unexpected_internal_field": "should-not-pass-through",
            }
        }
    ):
        response = auth_client.get(URL)

    assert response.status_code == 200, response.data
    assert response.data["result"]["batch"] == {
        "storage": "memory",
        "default_max_concurrency": 10,
        "max_body_bytes": 10485760,
        "result_retention_s": 3600,
    }


@pytest.mark.parametrize(
    "raw_config",
    [
        {},
        {"batch": None},
        {"batch": "invalid"},
        {"batch": {}},
        {
            "batch": {
                "storage": 123,
                "default_max_concurrency": True,
                "max_body_bytes": "10485760",
                "result_retention_s": "3600",
            }
        },
    ],
)
def test_config_read_omits_batch_when_unreported_or_malformed(auth_client, raw_config):
    with _gateway(config=raw_config):
        response = auth_client.get(URL)

    assert response.status_code == 200, response.data
    assert "batch" not in response.data["result"]
