from unittest.mock import MagicMock, patch

import pytest

from agentcc.models import AgentccOrgConfig
from agentcc.services.gateway_client import GatewayClientError

CONFIG = "/agentcc/gateways/default/config/"


def _config_read(auth_client, gateway_config, *, reachable=True):
    fake_client = MagicMock()
    if reachable:
        fake_client.health_check.return_value = {"status": "ok"}
    else:
        fake_client.health_check.side_effect = GatewayClientError("unreachable")
    fake_client.get_config.return_value = gateway_config
    with patch("agentcc.views.gateway.get_gateway_client", return_value=fake_client):
        resp = auth_client.get(CONFIG)
    assert resp.status_code == 200, resp.content
    return resp.json()["result"]


@pytest.mark.django_db
def test_gateway_config_surfaces_operator_guardrails(auth_client):
    fake_client = MagicMock()
    fake_client.health_check.return_value = {"status": "ok"}
    fake_client.get_config.return_value = {
        "guardrail_pipeline": {
            "enabled": True,
            "fail_open": False,
            "mode": "sequential",
            "operator_checks": [
                {
                    "name": "pii-detection",
                    "stage": "pre",
                    "action": "block",
                    "enabled": True,
                },
            ],
        }
    }

    with patch("agentcc.views.gateway.get_gateway_client", return_value=fake_client):
        resp = auth_client.get("/agentcc/gateways/default/config/")

    assert resp.status_code == 200
    payload = resp.json()["result"]
    assert payload["gateway"]["operator_guardrails"] == [
        {"name": "pii-detection", "stage": "pre", "action": "block", "enabled": True}
    ]
    assert payload["guardrail_pipeline"] == {
        "enabled": True,
        "fail_open": False,
        "mode": "sequential",
    }


@pytest.mark.django_db
def test_gateway_config_returns_a_disabled_guardrail_pipeline(auth_client):
    payload = _config_read(
        auth_client,
        {
            "guardrail_pipeline": {
                "enabled": False,
                "fail_open": True,
                "mode": "sequential",
                "operator_checks": [],
            }
        },
    )

    assert payload["guardrail_pipeline"] == {
        "enabled": False,
        "fail_open": True,
        "mode": "sequential",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "gateway_config",
    [
        {},
        {"guardrail_pipeline": {"fail_open": True, "mode": "sequential"}},
        {"guardrail_pipeline": {"enabled": "false", "mode": "sequential"}},
        {"guardrail_pipeline": {"enabled": 0}},
        {"guardrail_pipeline": "disabled"},
    ],
    ids=["no-pipeline", "no-enabled", "enabled-text", "enabled-number", "not-a-dict"],
)
def test_gateway_config_omits_a_pipeline_state_the_gateway_does_not_report(
    auth_client, gateway_config
):
    payload = _config_read(auth_client, gateway_config)

    assert "guardrail_pipeline" not in payload
    assert payload["gateway"]["status"] == "healthy"


@pytest.mark.django_db
def test_gateway_config_omits_the_pipeline_state_when_the_gateway_is_unreachable(
    auth_client,
):
    payload = _config_read(
        auth_client,
        {"guardrail_pipeline": {"enabled": False}},
        reachable=False,
    )

    assert "guardrail_pipeline" not in payload
    assert payload["gateway"]["status"] == "unreachable"


@pytest.mark.django_db
def test_update_config_persists_change_description(auth_client, organization):
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {
                "model_map": {"fast": "openai"},
                "change_description": "Route fast alias to OpenAI",
            },
            format="json",
        )

    assert resp.status_code == 200, resp.content
    stored = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True
        )
        .order_by("-version")
        .first()
    )
    assert stored is not None
    assert stored.change_description == "Route fast alias to OpenAI"
