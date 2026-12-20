from unittest.mock import MagicMock, patch

import pytest

from agentcc.models import AgentccOrgConfig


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
