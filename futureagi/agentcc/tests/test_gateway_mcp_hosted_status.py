"""Tests for hosted vs self-hosted MCP/tools/triggers status propagation."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentcc.serializers.contracts import (
    GatewayConfigResponseSerializer,
    GatewayMCPStatusResponseSerializer,
)
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.gateway_runtime import (
    extract_gateway_surface_capabilities,
    probe_gateway_runtime_capabilities,
)
from agentcc.views.gateway import AgentccGatewayViewSet


def test_extract_gateway_surface_capabilities_parses_known_blocks():
    caps = extract_gateway_surface_capabilities(
        {
            "deployment_profile": "hosted",
            "mcp": {"enabled": False},
            "tools": {"enabled": False},
            "triggers": {"enabled": False},
        }
    )
    assert caps == {
        "deployment_profile": "hosted",
        "mcp_enabled": False,
        "tools_enabled": False,
        "triggers_enabled": False,
    }


def test_extract_gateway_surface_capabilities_ignores_malformed_values():
    caps = extract_gateway_surface_capabilities(
        {
            "deployment_profile": "unknown",
            "mcp": {"enabled": "yes"},
            "tools": [],
            "triggers": None,
        }
    )
    assert caps == {}


def test_probe_gateway_runtime_capabilities_fails_closed_when_hosted_env(monkeypatch):
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    mock_client = MagicMock()
    mock_client.get_config.side_effect = GatewayClientError("down")

    caps = probe_gateway_runtime_capabilities(client=mock_client)
    assert caps == {
        "deployment_profile": "hosted",
        "reason": "gateway_unreachable",
    }


def test_probe_gateway_runtime_capabilities_marks_unreachable_without_hosted_env(
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    mock_client = MagicMock()
    mock_client.get_config.side_effect = GatewayClientError("down")

    caps = probe_gateway_runtime_capabilities(client=mock_client)
    assert caps == {"reason": "gateway_unreachable"}


def test_mcp_status_marks_gateway_unreachable_when_probe_raises_without_hosted_env(
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    mock_client = MagicMock()
    mock_client.get_config.side_effect = GatewayClientError("down")
    view = AgentccGatewayViewSet()
    fake_cfg = SimpleNamespace(
        mcp={"enabled": True, "servers": {"s1": {"url": "http://mcp"}}}
    )
    mock_qs = MagicMock()
    mock_qs.first.return_value = fake_cfg
    with (
        patch.object(view, "_current_org", return_value=SimpleNamespace(id="org-1")),
        patch(
            "agentcc.views.gateway.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=mock_qs,
        ),
        patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=mock_client,
        ),
    ):
        resp = view.mcp_status(_fake_request(), pk="default")
    assert resp.status_code == 200
    result = resp.data["result"]
    assert result["reason"] == "gateway_unreachable"
    assert "deployment_profile" not in result


def _fake_request():
    return SimpleNamespace(
        user=SimpleNamespace(organization=SimpleNamespace(id="org-1")),
        organization=SimpleNamespace(id="org-1"),
        workspace=None,
        META={},
    )


def _call_mcp_status(*, org_enabled: bool, gw_caps: dict):
    view = AgentccGatewayViewSet()
    fake_cfg = SimpleNamespace(
        mcp={"enabled": org_enabled, "servers": {"s1": {"url": "http://mcp"}}}
    )
    mock_qs = MagicMock()
    mock_qs.first.return_value = fake_cfg
    with (
        patch.object(view, "_current_org", return_value=SimpleNamespace(id="org-1")),
        patch(
            "agentcc.views.gateway.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=mock_qs,
        ),
        patch(
            "agentcc.views.gateway.probe_gateway_runtime_capabilities",
            return_value=gw_caps,
        ),
        patch(
            "agentcc.views.gateway.gateway_mcp_admin.get_status",
            side_effect=GatewayClientError("no status in this test"),
        ),
    ):
        resp = view.mcp_status(_fake_request(), pk="default")
    assert resp.status_code == 200
    return resp.data["result"]


@pytest.mark.parametrize(
    ("platform", "gateway", "offered"),
    [
        ("true", {"client_oauth_enabled": True}, True),
        ("true", {"client_oauth_enabled": False}, False),
        ("false", {"client_oauth_enabled": True}, False),
        # An older gateway does not say.
        ("true", {}, True),
        ("true", {"client_oauth_enabled": "no"}, True),
    ],
)
def test_mcp_status_offers_client_sign_in_only_when_the_gateway_serves_it(
    monkeypatch, platform, gateway, offered
):
    monkeypatch.setenv("AGENTCC_MCP_CLIENT_OAUTH_ENABLED", platform)
    caps = extract_gateway_surface_capabilities({"mcp": {"enabled": False, **gateway}})
    status = _call_mcp_status(org_enabled=True, gw_caps=caps)
    assert status["features"]["client_oauth"] is offered


def test_mcp_status_distinguishes_hosted_closed_from_self_hosted_off():
    hosted_closed = _call_mcp_status(
        org_enabled=True,
        gw_caps={
            "deployment_profile": "hosted",
            "mcp_enabled": False,
            "tools_enabled": False,
            "triggers_enabled": False,
        },
    )
    assert hosted_closed["enabled"] is False
    assert hosted_closed["reason"] == "gateway_mcp_disabled"
    assert hosted_closed["deployment_profile"] == "hosted"
    assert hosted_closed["gateway_mcp_enabled"] is False
    assert hosted_closed["gateway_tools_enabled"] is False
    assert hosted_closed["gateway_triggers_enabled"] is False

    self_hosted_off = _call_mcp_status(
        org_enabled=True,
        gw_caps={
            "deployment_profile": "self-hosted",
            "mcp_enabled": False,
            "tools_enabled": True,
            "triggers_enabled": True,
        },
    )
    assert self_hosted_off["enabled"] is False
    assert self_hosted_off["reason"] == "gateway_mcp_disabled"
    assert self_hosted_off["deployment_profile"] == "self-hosted"
    assert self_hosted_off["gateway_tools_enabled"] is True
    assert self_hosted_off["gateway_triggers_enabled"] is True


def test_mcp_status_fails_closed_when_hosted_profile_lacks_gateway_config():
    hosted_unknown = _call_mcp_status(
        org_enabled=True,
        gw_caps={"deployment_profile": "hosted"},
    )
    assert hosted_unknown["enabled"] is False
    assert hosted_unknown["reason"] == "gateway_mcp_disabled"
    assert hosted_unknown["deployment_profile"] == "hosted"
    assert hosted_unknown["gateway_mcp_enabled"] is False
    assert hosted_unknown["gateway_tools_enabled"] is False
    assert hosted_unknown["gateway_triggers_enabled"] is False


@pytest.mark.parametrize("org_enabled", [True, False])
def test_mcp_status_respects_org_toggle_when_gateway_mcp_open(org_enabled):
    res = _call_mcp_status(
        org_enabled=org_enabled,
        gw_caps={
            "deployment_profile": "self-hosted",
            "mcp_enabled": True,
            "tools_enabled": True,
            "triggers_enabled": False,
        },
    )
    assert res["enabled"] is org_enabled
    assert "reason" not in res
    assert res["deployment_profile"] == "self-hosted"
    assert res["gateway_mcp_enabled"] is True


@pytest.mark.parametrize("flag", [True, False])
def test_mcp_status_reports_virtual_servers_feature_from_the_save_switch(
    settings, flag
):
    settings.AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED = flag
    for gw_caps in ({"mcp_enabled": True}, {"reason": "gateway_unreachable"}):
        res = _call_mcp_status(org_enabled=True, gw_caps=gw_caps)
        assert res["features"]["virtual_servers"] is flag


@pytest.mark.parametrize(
    "raw, expected",
    [("true", True), ("false", False), (None, False)],
    ids=["on", "off", "unset"],
)
@pytest.mark.parametrize(
    "gw_caps",
    [{"mcp_enabled": True}, {"reason": "gateway_unreachable"}],
    ids=["reachable", "unreachable"],
)
def test_mcp_status_reports_siem_export_feature_from_the_deployment_switch(
    monkeypatch, gw_caps, raw, expected
):
    if raw is None:
        monkeypatch.delenv("AGENTCC_SIEM_EXPORT_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AGENTCC_SIEM_EXPORT_ENABLED", raw)

    result = _call_mcp_status(org_enabled=True, gw_caps=gw_caps)

    assert result["features"]["siem_export"] is expected
    # The console reads the answer through this contract, so it must keep the field.
    contract = GatewayMCPStatusResponseSerializer(
        data={"status": True, "result": result}
    )
    assert contract.is_valid(), contract.errors
    assert contract.validated_data["result"]["features"]["siem_export"] is expected


def test_contract_serializers_accept_runtime_profile_fields():
    mcp_ser = GatewayMCPStatusResponseSerializer(
        data={
            "status": True,
            "result": {
                "enabled": False,
                "sessions": 0,
                "tools": 0,
                "resources": 0,
                "prompts": 0,
                "servers": [],
                "reason": "gateway_mcp_disabled",
                "deployment_profile": "hosted",
                "gateway_mcp_enabled": False,
                "gateway_tools_enabled": False,
                "gateway_triggers_enabled": False,
                "features": {"virtual_servers": False},
            },
        }
    )
    assert mcp_ser.is_valid(), mcp_ser.errors

    cfg_ser = GatewayConfigResponseSerializer(
        data={
            "status": True,
            "result": {
                "providers": {},
                "gateway": {
                    "status": "healthy",
                    "deployment_profile": "hosted",
                    "mcp_enabled": False,
                    "tools_enabled": False,
                    "triggers_enabled": False,
                },
            },
        }
    )
    assert cfg_ser.is_valid(), cfg_ser.errors
