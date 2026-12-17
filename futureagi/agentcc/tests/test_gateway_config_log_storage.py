from unittest.mock import MagicMock, patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig

pytestmark = [pytest.mark.integration, pytest.mark.api]

URL = "/agentcc/gateways/default/config/"


def _gateway(health):
    client = MagicMock()
    client.health_check.return_value = health
    return patch("agentcc.views.gateway.get_gateway_client", return_value=client)


def test_config_read_reports_the_default_log_storage_mode(auth_client):
    with _gateway({}):
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["gateway_log_storage_mode"] == "raw_050"
    assert result["logging"] == {
        "request_logging": True,
        "storage_mode": "raw_050",
    }


def test_config_read_reports_storage_off(auth_client, organization):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": "off"},
    )
    with _gateway({}):
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["gateway_log_storage_mode"] == "off"
    assert result["logging"] == {"request_logging": False, "storage_mode": "off"}


def test_config_read_lifts_the_gateway_section_report(auth_client):
    health = {
        "org_sections_enforced": ["routing", "budgets"],
        "org_sections_not_enforced": {"cache": "no cache backend"},
    }
    with _gateway(health):
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["org_sections_enforced"] == ["routing", "budgets"]
    assert result["org_sections_not_enforced"] == {"cache": "no cache backend"}
    assert result["gateway"]["org_sections_not_enforced"] == {
        "cache": "no cache backend"
    }
