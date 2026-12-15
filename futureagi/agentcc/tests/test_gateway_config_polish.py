from unittest.mock import MagicMock, patch

import pytest

from agentcc.models import AgentccOrgConfig


@pytest.mark.django_db
def test_gateway_config_surfaces_enforced_sections_and_operator_guardrails(auth_client):
    fake_client = MagicMock()
    fake_client.health_check.return_value = {"status": "ok"}
    fake_client.get_config.return_value = {
        "org_sections_enforced": ["guardrails", "routing", "rate_limiting", "budgets"],
        "org_sections_not_enforced": {
            "cache": "response cache is disabled in config.yaml (cache.enabled: false)",
        },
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
        },
    }

    with patch("agentcc.views.gateway.get_gateway_client", return_value=fake_client):
        resp = auth_client.get("/agentcc/gateways/default/config/")

    assert resp.status_code == 200
    payload = resp.json()["result"]
    assert payload["org_sections_enforced"] == [
        "guardrails",
        "routing",
        "rate_limiting",
        "budgets",
    ]
    assert payload["org_sections_not_enforced"] == {
        "cache": "response cache is disabled in config.yaml (cache.enabled: false)",
    }
    assert payload["guardrail_pipeline"]["operator_checks"] == [
        {"name": "pii-detection", "stage": "pre", "action": "block", "enabled": True}
    ]
    assert (
        payload["gateway"]["org_sections_enforced"] == payload["org_sections_enforced"]
    )
    assert payload["gateway"]["cache_enabled"] is False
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


@pytest.mark.django_db
def test_update_config_rejects_change_description_without_sections(auth_client):
    resp = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {"change_description": "Only a note"},
        format="json",
    )
    assert resp.status_code == 400
