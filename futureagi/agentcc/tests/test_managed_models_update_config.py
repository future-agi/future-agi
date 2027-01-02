"""Tests for patching and pushing managed_models (including deny rules) via update-config."""

from __future__ import annotations

import copy
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from agentcc.contracts.gateway_admin import OrgConfig as GatewayOrgConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.contracts import GatewayConfigPatchRequestSerializer
from agentcc.services import (
    config_push,
    connector_catalog,
    connector_virtual_bundles,
    managed_tool_usage,
    mcp_revisions,
)
from agentcc.services.config_push import (
    OrgConfigRejected,
    _build_payload,
    validate_org_config,
)
from agentcc.services.gateway_admin import mcp_probe
from tfc.utils.serializer_fields import JsonValueField

UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"


def test_config_patch_serializer_accepts_open_json_managed_models():
    field = GatewayConfigPatchRequestSerializer().fields["managed_models"]
    assert isinstance(field.child, JsonValueField)

    valid = GatewayConfigPatchRequestSerializer(
        data={
            "managed_models": {
                "enabled": True,
                "deny_models": ["gpt-4o"],
                "deny_vendors": ["acme"],
            }
        }
    )
    assert valid.is_valid(), valid.errors

    invalid = GatewayConfigPatchRequestSerializer(
        data={"managed_models": "not-an-object"}
    )
    assert not invalid.is_valid()
    assert "managed_models" in invalid.errors


@patch("agentcc.services.config_push._assemble_providers", return_value={})
def test_build_payload_emits_managed_models_deny_rules(mock_providers):
    config = AgentccOrgConfig(
        managed_models={
            "enabled": True,
            "deny_models": ["gpt-4o", "claude-*"],
            "deny_vendors": ["acme"],
        }
    )

    payload = _build_payload("org-123", config)
    contract = GatewayOrgConfig.model_validate(payload)

    assert payload["managed_models"] == {
        "enabled": True,
        "deny_models": ["gpt-4o", "claude-*"],
        "deny_vendors": ["acme"],
    }
    assert contract.managed_models is not None
    assert contract.managed_models.deny_models == ["gpt-4o", "claude-*"]
    assert contract.managed_models.deny_vendors == ["acme"]


@patch("agentcc.services.config_push._assemble_providers", return_value={})
def test_build_payload_normalizes_camel_case_and_omits_empty_managed_models(
    mock_providers,
):
    empty_payload = _build_payload("org-123", AgentccOrgConfig(managed_models={}))
    assert "managed_models" not in empty_payload

    cleared_payload = _build_payload(
        "org-123", AgentccOrgConfig(managed_models={"denyModels": []})
    )
    assert cleared_payload["managed_models"] == {"deny_models": []}


@patch("agentcc.services.config_push._assemble_providers", return_value={})
@patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
@patch("agentcc.services.config_push._load_routing_policies", return_value=[])
@patch("agentcc.services.config_push._load_metadata_properties", return_value=[])
@patch("agentcc.services.config_push.resolve_org_log_storage_mode", return_value="off")
@patch("agentcc.services.config_push.bulk_budget_error", return_value=None)
def test_validate_org_config_rejects_invalid_managed_models(
    _mock_budget,
    _mock_storage,
    _mock_meta,
    _mock_routing,
    _mock_policies,
    _mock_providers,
):
    bad = AgentccOrgConfig(
        managed_models={"deny_models": "not-a-list"},
    )
    with pytest.raises(OrgConfigRejected):
        validate_org_config(bad)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestManagedModelsUpdateConfig:
    def test_update_config_saves_merges_and_pushes_deny_rules(
        self, auth_client, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": True, "deny_vendors": ["legacy-vendor"]},
            tools={"managed": {"enabled": True}},
            identity={"require_human_sponsor": True},
        )
        pushed_payloads: list[dict] = []

        def capture_push(org_id, config):
            with patch(
                "agentcc.services.config_push._assemble_providers", return_value={}
            ):
                pushed_payloads.append(_build_payload(org_id, config))
            return True

        with patch("agentcc.views.gateway.push_org_config", side_effect=capture_push):
            resp1 = auth_client.post(
                UPDATE_CONFIG,
                {"managed_models": {"deny_models": ["gpt-4o", "claude-*"]}},
                format="json",
            )
            assert resp1.status_code == status.HTTP_200_OK, resp1.json()
            assert resp1.json()["result"]["version"] == 2
            assert resp1.json()["result"]["gateway_synced"] is True

            resp2 = auth_client.post(
                UPDATE_CONFIG,
                {"managed_models": {"deny_vendors": ["acme"]}},
                format="json",
            )
            assert resp2.status_code == status.HTTP_200_OK, resp2.json()

            resp3 = auth_client.post(
                UPDATE_CONFIG,
                {"cache": {"enabled": True}},
                format="json",
            )
            assert resp3.status_code == status.HTTP_200_OK, resp3.json()

            resp4 = auth_client.post(
                UPDATE_CONFIG,
                {"managed_models": {"deny_models": []}},
                format="json",
            )
            assert resp4.status_code == status.HTTP_200_OK, resp4.json()

        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert active.version == 5
        assert active.managed_models == {
            "enabled": True,
            "deny_models": [],
            "deny_vendors": ["acme"],
        }
        # Untouched v2 sections survive both managed_models and unrelated updates.
        assert active.tools == {"managed": {"enabled": True}}
        assert active.identity == {"require_human_sponsor": True}
        assert active.cache == {"enabled": True}

        assert pushed_payloads[0]["managed_models"] == {
            "enabled": True,
            "deny_models": ["gpt-4o", "claude-*"],
            "deny_vendors": ["legacy-vendor"],
        }
        assert pushed_payloads[1]["managed_models"] == {
            "enabled": True,
            "deny_models": ["gpt-4o", "claude-*"],
            "deny_vendors": ["acme"],
        }
        assert pushed_payloads[3]["managed_models"] == {
            "enabled": True,
            "deny_models": [],
            "deny_vendors": ["acme"],
        }

    @pytest.mark.parametrize(
        "bad_managed_models",
        [
            {"deny_models": "gpt-4o"},
            {"unknown_setting": True},
        ],
    )
    def test_update_config_rejects_invalid_managed_models_and_rolls_back(
        self, auth_client, organization, bad_managed_models
    ):
        before = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": True},
        )

        with patch("agentcc.views.gateway.push_org_config") as mock_push:
            resp = auth_client.post(
                UPDATE_CONFIG,
                {"managed_models": bad_managed_models},
                format="json",
            )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Unknown field." not in resp.content.decode()
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert active.pk == before.pk
        assert active.managed_models == {"enabled": True}
        mock_push.assert_not_called()

    def test_update_config_rejects_push_only_upstream_keys(
        self, auth_client, organization
    ):
        secret = "sk-or-test-push-only-secret"
        before = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": True},
        )

        with patch("agentcc.views.gateway.push_org_config") as mock_push:
            resp = auth_client.post(
                UPDATE_CONFIG,
                {
                    "managed_models": {
                        "enabled": True,
                        "upstream_keys": {
                            "openrouter": {"api_key": secret, "key_hash": "kh_1"}
                        },
                    }
                },
                format="json",
            )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        body = resp.content.decode()
        assert "managed_models.upstream_keys" in body
        assert secret not in body
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert active.pk == before.pk
        mock_push.assert_not_called()


@pytest.fixture
def gateway():
    """The gateway client every push goes through, recording each push."""
    client = MagicMock()
    with patch.object(config_push, "get_gateway_client", return_value=client):
        yield client


def _active_config(org):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )


def _sync_routing_policies(org, user, client):
    response = client.post("/agentcc/routing-policies/sync/", {}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content


_LISTING = {
    "ok": True,
    "era": "2025-06-18",
    "tools": [{"name": "search", "read_only_hint": True}],
    "tool_count": 1,
    "tools_hash": "a" * 64,
}


def _connect_server(org, user, client):
    with patch.object(mcp_probe, "probe", return_value=_LISTING):
        connector_catalog.add_connector(
            org,
            "cloudflare-docs-mcp",
            provider_id="vendor-mcp",
            mode="agent",
            url_variables={},
            actor=user,
        )


def _remove_server(org, user, client):
    connector_catalog.remove_connector(org, "aws-knowledge-mcp", actor=user)


def _save_bundle(org, user, client):
    connector_virtual_bundles.save_virtual_bundle(
        org, slug="ops-bundle", connectors=["github"], actor=user
    )


def _edit_mcp(org, user, client):
    def updater(config):
        config.mcp = {**config.mcp, "pinning": {"mode": "quarantine"}}

    mcp_revisions.write_config_version_with(
        org, updater, description="Pin tools", user=user
    )


KEPT_SECTIONS = {
    "managed_models": {"enabled": True, "deny_models": ["example-model"]},
    "tools": {"policy": {"zdr_required": True}},
    "identity": {"require_human_sponsor": True},
}


@pytest.mark.integration
@pytest.mark.django_db
class TestUnrelatedSavesKeepTheSections:
    @pytest.mark.parametrize(
        "save",
        [
            _sync_routing_policies,
            _connect_server,
            _remove_server,
            _save_bundle,
            _edit_mcp,
        ],
    )
    def test_the_new_version_and_its_push_keep_the_sections(
        self, save, organization, user, auth_client, gateway
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {
                    "github": {"url": "https://api.github.com/mcp"},
                    "aws-knowledge-mcp": {
                        "url": "https://knowledge-mcp.global.api.aws",
                        "catalog_ref": "aws-knowledge-mcp/vendor-mcp@1.0.0",
                    },
                },
            },
            **copy.deepcopy(KEPT_SECTIONS),
        )

        save(organization, user, auth_client)

        active = _active_config(organization)
        assert active.version == 2
        assert {name: getattr(active, name) for name in KEPT_SECTIONS} == KEPT_SECTIONS
        sent = gateway.set_org_config.call_args_list[-1].args[1]
        assert sent["managed_models"] == KEPT_SECTIONS["managed_models"]

    def test_the_managed_tools_switch_keeps_the_sections(
        self, organization, user, workspace
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            **copy.deepcopy(KEPT_SECTIONS),
        )

        managed_tool_usage.apply_settings_change(
            organization, workspace, {"enabled": False}, user
        )

        active = _active_config(organization)
        assert active.version == 2
        assert {name: getattr(active, name) for name in KEPT_SECTIONS} == {
            **KEPT_SECTIONS,
            "tools": {**KEPT_SECTIONS["tools"], "managed": {"enabled": False}},
        }
        settings = managed_tool_usage.settings_for(organization, workspace)
        assert settings["org_enabled"] is False
