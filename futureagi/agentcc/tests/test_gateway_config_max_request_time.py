"""The config read names the longest any request may run on this gateway."""

from unittest.mock import MagicMock, patch

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.api]

URL = "/agentcc/gateways/default/config/"


def _read(auth_client, config):
    client = MagicMock()
    client.health_check.return_value = {}
    client.get_config.return_value = config
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    return response.data["result"]


def test_the_maximum_is_passed_on_without_the_rest_of_the_server_block(auth_client):
    result = _read(
        auth_client, {"server": {"max_request_timeout_ms": 300000, "host": "10.0.0.1"}}
    )

    assert result["gateway"]["max_request_timeout_ms"] == 300000
    assert "server" not in result
    assert "10.0.0.1" not in str(result)


@pytest.mark.parametrize(
    "server",
    [None, "invalid", {}]
    + [{"max_request_timeout_ms": value} for value in (0, -1, True, "300000", None)],
)
def test_no_maximum_is_named_when_none_is_reported(auth_client, server):
    result = _read(auth_client, {"server": server})

    assert "max_request_timeout_ms" not in result["gateway"]
