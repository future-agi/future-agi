"""W12 key-based client installs are independent of every OAuth release gate."""

import pytest
from django.conf import settings
from django.test import override_settings

from agentcc import mcp_features
from agentcc.serializers.contracts import MCPFeaturesSerializer
from agentcc.tests.test_mcp_admin_api import GATEWAY, V1_STATUS, faked_gateway

FLAG = "AGENTCC_MCP_CLIENT_INSTALLS_ENABLED"
OTHER_FLAGS = {
    "AGENTCC_MCP_CLIENT_OAUTH_ENABLED": False,
    "AGENTCC_MCP_K2_APPS_ENABLED": False,
}
# The release gates that are not OAuth, pinned off so the expected features
# do not depend on the deployment default.
RELEASE_GATES_OFF = {
    "AGENTCC_MCP_CATALOG_ENABLED": False,
    "AGENTCC_MCP_CREDENTIAL_VAULT_ENABLED": False,
    "AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED": False,
}


def pin_oauth_off(monkeypatch):
    # Client OAuth and K2 apps are on by default; off is the env switch.
    for name in OTHER_FLAGS:
        monkeypatch.setenv(name, "false")


def expected_features(client_installs):
    return {
        "catalog": False,
        "credential_vault": False,
        "virtual_servers": False,
        "upstream_oauth": False,
        "client_oauth": False,
        "k2_apps": False,
        "client_installs": client_installs,
        "tool_call_explorer": False,
        "tool_call_download": False,
        "siem_export": False,
        "approvals": True,
    }


def test_deployment_default_is_off():
    assert getattr(settings, FLAG, None) is False


@pytest.mark.parametrize("value", [False, None, "true", 1, True])
def test_client_installs_requires_explicit_boolean(value, monkeypatch):
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "false")
    pin_oauth_off(monkeypatch)
    with override_settings(**{**OTHER_FLAGS, **RELEASE_GATES_OFF, FLAG: value}):
        features = mcp_features.capabilities()
    assert features == expected_features(value is True)
    serializer = MCPFeaturesSerializer(data=features)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data == features


def test_missing_client_installs_setting_is_off_even_with_oauth_on(monkeypatch):
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    with override_settings(**dict.fromkeys(OTHER_FLAGS, True), **{FLAG: True}):
        delattr(settings, FLAG)
        assert mcp_features.capabilities()["client_installs"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [False, True])
def test_status_reports_deployment_capability_without_enabling_oauth(
    auth_client, enabled, monkeypatch
):
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "false")
    pin_oauth_off(monkeypatch)
    with (
        override_settings(**{**OTHER_FLAGS, **RELEASE_GATES_OFF, FLAG: enabled}),
        faked_gateway() as gateway,
    ):
        gateway.on("GET", "/-/mcp/status", body=V1_STATUS)
        response = auth_client.get(f"{GATEWAY}/mcp-status/")
    assert response.status_code == 200, response.json()
    assert gateway.calls_to("GET", "/-/mcp/status")
    assert response.json()["result"]["features"] == expected_features(enabled)
