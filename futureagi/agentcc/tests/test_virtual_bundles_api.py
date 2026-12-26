"""Integration and API tests for /agentcc/connectors/virtual-bundles/."""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import resolve

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import validate_org_config
from agentcc.services.gateway_client import GatewayClientError
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

VIRTUAL_BUNDLES_URL = "/agentcc/connectors/virtual-bundles/"


def _client_with_role(organization, role_name: str, level: int, workspace=None):
    user = User.objects.create_user(
        email=f"{role_name.lower().replace(' ', '-')}-{organization.id}@example.com",
        password="testpassword123",
        name=f"Bundle {role_name}",
        organization=organization,
        organization_role=role_name,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role_name, "level": level, "is_active": True},
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    if workspace is not None:
        client.set_workspace(workspace)
    return client


@pytest.mark.unit
def test_virtual_bundles_route_resolves():
    assert resolve(VIRTUAL_BUNDLES_URL).url_name == "agentcc-connector-virtual-bundles"


@pytest.mark.integration
@pytest.mark.api
class TestVirtualBundlesAPI:
    def _seed_connected_org(self, org):
        return AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {
                    "github": {"url": "https://api.github.com/mcp"},
                    "linear": {"url": "https://mcp.linear.app/mcp"},
                    "slack": {"url": "https://mcp.slack.com/mcp"},
                },
                "virtual_servers": {
                    "github": {
                        "id": "vs_01M4ZEB9E0J3AADR85Z4T4428A",
                        "members": ["github"],
                        "tools": {"exclude": ["delete_repo"]},
                        "approval": {"require": "listed", "tools": ["create_issue"]},
                    }
                },
            },
        )

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_save_and_list_virtual_bundle_persists_chosen_members_and_write_approval(
        self, gateway_request, auth_client, user
    ):
        self._seed_connected_org(user.organization)

        resp = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {
                "slug": "ops_bundle",
                "title": "Ops Bundle",
                "connectors": ["github", "linear", "github"],
                "mode": "router",
                "require_approval_for_write": True,
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()
        body = resp.json()["result"]
        assert body["slug"] == "ops-bundle"
        assert body["endpoint_path"] == "/mcp/v/ops-bundle"
        assert re.fullmatch(r"^vs_[0-9A-HJKMNP-TV-Z]{26}$", body["virtual_server_id"])
        assert body["members"] == ["github", "linear"]
        assert "slack" not in body["members"]
        assert body["mode"] == "search"
        assert body["require_approval_for_write"] is True
        assert body["approval"] == {
            "require": "write",
            "validity": "once",
            "tools": ["github__create_issue"],
        }
        assert body["version"] == 2
        assert body["gateway_synced"] is True
        assert gateway_request.called

        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        assert active.version == 2
        validate_org_config(active)
        stored_vs = active.mcp["virtual_servers"]["ops-bundle"]
        assert stored_vs["id"] == body["virtual_server_id"]
        assert stored_vs["members"] == ["github", "linear"]
        assert stored_vs["tools"] == {"exclude": ["github__delete_repo"]}
        assert stored_vs["approval"]["require"] == "write"
        assert active.mcp["enabled"] is True

        # GET returns persisted bundles (excluding single-connector server entry "github").
        list_resp = auth_client.get(VIRTUAL_BUNDLES_URL)
        assert list_resp.status_code == 200, list_resp.json()
        bundles = list_resp.json()["result"]["bundles"]
        assert [b["slug"] for b in bundles] == ["ops-bundle"]
        assert bundles[0]["virtual_server_id"] == body["virtual_server_id"]
        assert bundles[0]["endpoint_path"] == "/mcp/v/ops-bundle"
        assert bundles[0]["require_approval_for_write"] is True

        # Updating preserves existing virtual_server_id.
        update_resp = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {
                "slug": "ops-bundle",
                "title": "Ops Bundle Updated",
                "connectors": ["github"],
                "mode": "direct",
                "require_approval_for_write": True,
            },
            format="json",
        )
        assert update_resp.status_code == 200, update_resp.json()
        assert (
            update_resp.json()["result"]["virtual_server_id"]
            == body["virtual_server_id"]
        )
        assert update_resp.json()["result"]["members"] == ["github"]
        assert update_resp.json()["result"]["mode"] == "direct"
        assert update_resp.json()["result"]["version"] == 3

    @pytest.mark.parametrize("default", ["default_for_org", "defaultForOrg"])
    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_a_bundle_saved_again_stays_the_organization_default(
        self, gateway_request, auth_client, user, default
    ):
        config = self._seed_connected_org(user.organization)
        config.mcp["virtual_servers"]["ops-bundle"] = {
            "members": ["linear"],
            "mode": "direct",
            "access": {default: True},
        }
        config.save()

        resp = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {
                "slug": "ops-bundle",
                "title": "Ops Bundle",
                "connectors": ["linear", "slack"],
                "mode": "direct",
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        stored_vs = active.mcp["virtual_servers"]["ops-bundle"]
        assert stored_vs["members"] == ["linear", "slack"]
        assert stored_vs["access"] == {"default_for_org": True}

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_save_reports_gateway_synced_false_when_push_fails(
        self, gateway_request, auth_client, user
    ):
        self._seed_connected_org(user.organization)
        gateway_request.side_effect = GatewayClientError("gateway unreachable")

        resp = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {
                "slug": "unsynced-bundle",
                "connectors": ["github"],
                "mode": "direct",
                "require_approval_for_write": True,
            },
            format="json",
        )
        assert resp.status_code == 200, resp.json()
        result = resp.json()["result"]
        assert result["gateway_synced"] is False
        assert "gateway_warning" in result
        assert AgentccOrgConfig.no_workspace_objects.filter(
            organization=user.organization,
            is_active=True,
            deleted=False,
            version=2,
        ).exists()

    def test_post_returns_400_mcp_virtual_servers_disabled_when_setting_off(
        self, auth_client, user
    ):
        self._seed_connected_org(user.organization)

        with override_settings(AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED=False):
            resp = auth_client.post(
                VIRTUAL_BUNDLES_URL,
                {
                    "slug": "blocked-bundle",
                    "connectors": ["github"],
                    "mode": "search",
                    "require_approval_for_write": True,
                },
                format="json",
            )
            assert resp.status_code == 400
            assert resp.json()["code"] == "mcp_virtual_servers_disabled"

            get_resp = auth_client.get(VIRTUAL_BUNDLES_URL)
            assert get_resp.status_code == 200
            assert get_resp.json()["result"]["bundles"] == []

    def test_post_returns_400_mcp_virtual_servers_disabled_when_env_off(
        self, auth_client, user, monkeypatch
    ):
        self._seed_connected_org(user.organization)
        monkeypatch.setenv("AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED", "false")

        resp = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {
                "slug": "blocked-env-bundle",
                "connectors": ["github"],
                "mode": "search",
                "require_approval_for_write": True,
            },
            format="json",
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "mcp_virtual_servers_disabled"

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_status_features_follow_the_switch_the_save_checks(
        self, gateway_request, auth_client, user, monkeypatch
    ):
        # The console reads features.virtual_servers from this payload to leave
        # the bundle drawer's preview state; the frontend hub test replays it.
        self._seed_connected_org(user.organization)
        monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
        monkeypatch.delenv("AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED", raising=False)
        gateway_request.side_effect = lambda method, path, *args, **kwargs: (
            {
                "deployment_profile": "self-hosted",
                "mcp": {"enabled": True, "virtual_servers_enabled": True},
                "tools": {"enabled": True},
                "triggers": {"enabled": False},
            }
            if (method, path) == ("GET", "/-/config")
            else {}
        )
        status_url = "/agentcc/gateways/default/mcp-status/"

        on = auth_client.get(status_url)
        assert on.status_code == 200
        result = on.json()["result"]
        # jsonb keeps its own key order, so compare the server list by id.
        result["servers"] = sorted(result["servers"], key=lambda s: s["id"])
        assert result == {
            "enabled": True,
            "sessions": 0,
            "tools": 0,
            "resources": 0,
            "prompts": 0,
            "servers": [
                {"id": "github", "status": "configured"},
                {"id": "linear", "status": "configured"},
                {"id": "slack", "status": "configured"},
            ],
            "deployment_profile": "self-hosted",
            "gateway_mcp_enabled": True,
            "gateway_tools_enabled": True,
            "gateway_triggers_enabled": False,
            "features": {
                "approvals": True,
                "virtual_servers": True,
                "catalog": True,
                "credential_vault": True,
                "client_oauth": True,
                "upstream_oauth": True,
                "connector_oauth_callback_v2": True,
                "k2_apps": True,
                "client_installs": True,
                "tool_call_explorer": True,
                "tool_call_download": True,
                "siem_export": False,
            },
        }

        with override_settings(AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED=False):
            off = auth_client.get(status_url)
            assert off.status_code == 200
            assert off.json()["result"]["features"]["virtual_servers"] is False
            refused = auth_client.post(
                VIRTUAL_BUNDLES_URL,
                {
                    "slug": "preview-bundle",
                    "connectors": ["github"],
                    "mode": "search",
                    "require_approval_for_write": True,
                },
                format="json",
            )
            assert refused.status_code == 400
            assert refused.json()["code"] == "mcp_virtual_servers_disabled"

    def test_a_section_in_the_other_spelling_is_left_to_its_admin(
        self, auth_client, user
    ):
        config = self._seed_connected_org(user.organization)
        config.mcp["virtualServers"] = config.mcp.pop("virtual_servers")
        config.save()
        before = config.mcp

        refused = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {"slug": "ops-bundle", "connectors": ["linear"]},
            format="json",
        )
        assert refused.status_code == 409
        assert refused.json()["code"] == "connector_mcp_config_spelling"
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        assert active.version == 1
        assert active.mcp == before

    def test_conflicts_permissions_and_cross_org_workspace_isolation(
        self, auth_client, user
    ):
        self._seed_connected_org(user.organization)

        unconnected = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {"slug": "missing-conn", "connectors": ["not-connected"]},
            format="json",
        )
        assert unconnected.status_code == 409
        assert unconnected.json()["code"] == "bundle_connector_not_connected"

        conflict_slug = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {"slug": "github", "connectors": ["github"]},
            format="json",
        )
        assert conflict_slug.status_code == 409
        assert conflict_slug.json()["code"] == "bundle_slug_conflicts_connector"

        member_client = _client_with_role(
            user.organization, OrganizationRoles.MEMBER.value, Level.MEMBER
        )
        member_write = member_client.post(
            VIRTUAL_BUNDLES_URL,
            {"slug": "member-try", "connectors": ["github"]},
            format="json",
        )
        assert member_write.status_code == 403

        peer_org = Organization.objects.create(name="Peer Org")
        peer_ws = Workspace.objects.create(name="Peer WS", organization=peer_org)
        auth_client.set_workspace(peer_ws)
        cross_ws = auth_client.get(VIRTUAL_BUNDLES_URL)
        assert cross_ws.status_code == 403
