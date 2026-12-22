from unittest.mock import patch

import pytest

from agentcc.models import AgentccOrgConfig
from agentcc.services.config_push import _build_payload


@pytest.mark.django_db
def test_update_config_saves_and_pushes_managed_models_deny_rules(
    auth_client, organization
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        managed_models={"enabled": True},
        is_active=True,
    )

    pushed = {}

    def _capture_push(org_id, config, **kwargs):
        pushed["org_id"] = org_id
        pushed["config"] = config
        return True

    with patch("agentcc.views.gateway.push_org_config", side_effect=_capture_push):
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {
                "managed_models": {
                    "deny_models": ["gpt-4o"],
                    "deny_vendors": ["acme"],
                }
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
    assert stored.version == 2
    assert stored.managed_models == {
        "enabled": True,
        "deny_models": ["gpt-4o"],
        "deny_vendors": ["acme"],
    }
    assert pushed["org_id"] == str(organization.id)
    payload = _build_payload(str(organization.id), pushed["config"])
    assert payload["managed_models"] == {
        "enabled": True,
        "deny_models": ["gpt-4o"],
        "deny_vendors": ["acme"],
    }


@pytest.mark.django_db
def test_update_config_other_section_preserves_managed_models_tools_identity(
    auth_client, organization
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        managed_models={"enabled": True, "deny_models": ["gpt-4o"]},
        tools={"policy": {"default": "allow"}},
        identity={"require_human_sponsor": True},
        is_active=True,
    )

    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"model_map": {"fast": "openai"}},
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
    assert stored.version == 2
    assert stored.managed_models == {"enabled": True, "deny_models": ["gpt-4o"]}
    assert stored.tools == {"policy": {"default": "allow"}}
    assert stored.identity == {"require_human_sponsor": True}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_managed_models",
    [
        {"deny_models": "gpt-4o"},
        {"unknown_managed_models_key": True},
    ],
)
def test_update_config_rejects_invalid_managed_models_schema(
    auth_client, organization, bad_managed_models
):
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"managed_models": bad_managed_models},
            format="json",
        )

    assert resp.status_code == 400, resp.content
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("secret_key", ["upstream_keys", "upstreamKeys"])
def test_update_config_rejects_push_only_managed_models_upstream_keys(
    auth_client, organization, secret_key
):
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"managed_models": {secret_key: {"openai": "synthetic-key"}}},
            format="json",
        )

    assert resp.status_code == 400, resp.content


@pytest.mark.django_db
def test_build_payload_omits_empty_managed_models_and_includes_populated(organization):
    empty_cfg = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        managed_models={},
        is_active=True,
    )
    empty_payload = _build_payload(str(organization.id), empty_cfg)
    assert "managed_models" not in empty_payload

    empty_cfg.managed_models = {
        "deny_models": ["gpt-4o"],
        "deny_vendors": ["acme"],
    }
    populated_payload = _build_payload(str(organization.id), empty_cfg)
    assert populated_payload["managed_models"] == {
        "deny_models": ["gpt-4o"],
        "deny_vendors": ["acme"],
    }
