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
from agentcc import mcp_features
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
            "also_tools": ["github/create_issue", "github__create_issue"],
        }
        assert (body["closed_tools"], body["waiting_tools"]) == ([], [])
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
        # Hidden without its server on the own server, where it hides nothing.
        assert "tools" not in stored_vs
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
        # On by default only when self-hosted: set them, so the answer does not
        # depend on the environment the tests run in.
        monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
        monkeypatch.setenv(mcp_features.CLIENT_OAUTH, "true")
        monkeypatch.setenv(mcp_features.K2_APPS, "true")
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


@pytest.mark.integration
@pytest.mark.api
class TestABundleThatIsSavedAgain:
    """A save changes what it names. What somebody set on the bundle, or on
    the server of a connector that comes in, still holds after it."""

    # Everything a virtual server can have (agentcc-admin.schema.json).
    BUNDLE = {
        "id": "vs_01M4ZEB9E0J3AADR85Z4T4428B",
        "title": "Desk tools",
        "description": "For the support desk",
        "members": ["github"],
        "tools": {"include": ["github/*"], "exclude": ["github/delete_repo"]},
        "overrides": {
            "github/create_issue": {"name": "open_ticket", "title": "Open a ticket"},
            "github/merge": {"hidden": True},
        },
        "naming": "flat",
        "mode": "direct",
        "step_profiles": {"plan": {"include": ["github/read"]}},
        "access": {
            "keys": ["key-1"],
            "agents": ["agent-1"],
            "users": ["user-1", "group:ws-1"],
            "default_for_org": True,
            "rules": [
                {"match": {"key_ids": ["key-2"]}, "allow": ["github/read"]},
                {"match": {}, "deny": ["github/secrets"]},
            ],
        },
        "approval": {"require": "write", "validity": "ttl", "ttl_seconds": 60},
        "budgets": {
            "max_tool_calls_per_run": 20,
            "max_tool_usd_per_run": 1.5,
            "rpm_per_key": 30,
            "per_tool": {"github/read": {"rpm": 5}},
        },
        "cache_scope": "private",
    }

    @pytest.fixture(autouse=True)
    def _gateway(self):
        with patch("agentcc.services.gateway_client.GatewayClient._request"):
            yield

    def _seed(self, org, desk=None, **own):
        """The org with github and slack connected, ``own`` their own servers,
        and the bundle "desk"."""
        servers = {n: {"url": f"https://{n}.example.com"} for n in ("github", "slack")}
        virtual = {slug: {"members": [slug], **entry} for slug, entry in own.items()}
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": servers,
                "virtual_servers": {**virtual, **({"desk": desk} if desk else {})},
            },
        )
        validate_org_config(config)

    def _save(self, client, connectors=("github",), **sent):
        response = client.post(
            VIRTUAL_BUNDLES_URL,
            {"slug": "desk", "connectors": list(connectors), **sent},
            format="json",
        )
        assert response.status_code == 200, response.json()
        return response.json()["result"]

    def _desk(self, org):
        config = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True, deleted=False
        )
        validate_org_config(config)
        return config.mcp["virtual_servers"]["desk"]

    @pytest.mark.parametrize(
        ("sent", "changed"),
        [
            ({}, {}),
            ({"mode": "search"}, {"mode": "search"}),
            ({"title": "Desk"}, {"title": "Desk"}),
            ({"description": "New"}, {"description": "New"}),
        ],
    )
    def test_keeps_what_it_does_not_name(self, auth_client, user, sent, changed):
        # What the server of its connector shows, allows and limits came in with
        # it once. The bundle may say something else since.
        self._seed(
            user.organization,
            self.BUNDLE,
            github={
                "tools": {"include": ["github/read"]},
                "access": {"rules": [{"match": {}, "allow": ["github/read"]}]},
                "budgets": {"rpm_per_key": 1},
            },
        )
        result = self._save(auth_client, **sent)
        wanted = {**self.BUNDLE, **changed}
        assert self._desk(user.organization) == wanted
        for name in ("title", "description", "mode", "members", "approval"):
            assert result[name] == wanted[name]

    def test_keeps_a_setting_this_version_does_not_know(self, auth_client, user):
        self._seed(user.organization, self.BUNDLE)
        config = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True
        )
        config.mcp["virtual_servers"]["desk"]["later"] = {"wall": ["github/read"]}
        config.save()
        with patch("agentcc.services.connector_virtual_bundles.validate_org_config"):
            self._save(auth_client)
        saved = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True
        )
        desk = saved.mcp["virtual_servers"]["desk"]
        assert desk["later"] == {"wall": ["github/read"]}

    def test_groups_replace_groups_only(self, auth_client, user):
        self._seed(user.organization, self.BUNDLE)
        self._save(auth_client, allowed_groups=["ws-2"])
        access = self._desk(user.organization)["access"]
        assert access == {
            **self.BUNDLE["access"],
            "users": ["user-1", "group:ws-2"],
        }

    def test_the_list_goes_out_of_every_virtual_server_at_once(self, auth_client, user):
        """What the release note says to do before the app goes back a version."""
        rule = {"require": "write", "validity": "once"}
        held = {"approval": {**rule, "also_tools": ["github/read"]}}
        self._seed(user.organization, {**self.BUNDLE, **held}, github=held)
        without = {"approval": {"also_tools": None}}
        response = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"mcp": {"virtual_servers": {"desk": without, "github": without}}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        config = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        for virtual_server in config.mcp["virtual_servers"].values():
            assert virtual_server["approval"] == rule
        # The rest of the bundle is as it was.
        assert config.mcp["virtual_servers"]["desk"] == {
            **self.BUNDLE,
            "approval": rule,
        }

    @pytest.mark.parametrize("member", ["github", "github@work"])
    def test_what_is_hidden_or_denied_later_is_so_in_the_bundle_too(
        self, auth_client, user, member
    ):
        self._seed(
            user.organization,
            {**self.BUNDLE, "members": [member]},
            github={
                "tools": {"exclude": ["github/ban", "github/delete_repo"]},
                "overrides": {
                    "github/wipe": {"hidden": True},
                    "github/read": {"title": "Read", "hidden": False},
                },
                "access": {
                    "rules": [
                        {"match": {}, "deny": ["github/invite"]},
                        {
                            "match": {"key_ids": ["key-3"]},
                            "allow": ["github/read"],
                            "deny": ["github/post"],
                        },
                    ]
                },
            },
        )
        result = self._save(auth_client, [member])
        names = ("ban", "wipe", "invite", "post")
        assert result["closed_tools"] == [f"{member}/{name}" for name in names]
        desk = self._desk(user.organization)
        allowed = self.BUNDLE["access"]["rules"][0]
        wanted = {
            **self.BUNDLE,
            "members": [member],
            "tools": {
                "include": ["github/*"],
                "exclude": ["github/delete_repo", "github/ban", "github/wipe"],
            },
            "access": {
                **self.BUNDLE["access"],
                "rules": [
                    allowed,
                    # Denied to one key there, to everybody in the bundle.
                    {
                        "match": {},
                        "deny": ["github/secrets", "github/invite", "github/post"],
                    },
                ],
            },
        }
        assert desk == wanted

        # Shown again there, it stays hidden here: nothing is taken away.
        config = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True
        )
        del config.mcp["virtual_servers"]["github"]
        config.save()
        self._save(auth_client, [member])
        assert self._desk(user.organization) == wanted

    def test_a_connector_brings_what_holds_for_its_tools(self, auth_client, user):
        slack = {
            "tools": {
                "include": ["slack/read", "slack/post", "slack/ban"],
                "exclude": ["slack/ban"],
            },
            "overrides": {
                "slack/post": {"title": "Post"},
                "slack/wipe": {"hidden": True},
            },
            "access": {
                "rules": [
                    {"match": {}, "deny": ["slack/invite"]},
                    {
                        "match": {"key_ids": ["key-9"]},
                        "allow": ["slack/read"],
                        "deny": ["slack/post"],
                    },
                ]
            },
            "budgets": {
                "rpm_per_key": 4,
                "max_tool_calls_per_run": 9,
                "per_tool": {"slack/post": {"rpm": 2}, "slack/*": {"rpm": 6}},
            },
        }
        limits = {
            "slack/post": {"rpm": 2},
            "slack/*": {"rpm": 4, "max_calls_per_run": 9},
        }
        self._seed(user.organization, slack=slack)

        # A new bundle. Of github everything is shown, as before.
        self._save(auth_client, ["github", "slack"], require_approval_for_write=False)
        desk = self._desk(user.organization)
        assert desk["tools"] == {
            "include": ["github/*", "slack/read", "slack/post", "slack/ban"],
            "exclude": ["slack/ban", "slack/wipe"],
        }
        assert desk["access"]["rules"] == [
            {"match": {"key_ids": ["key-9"]}, "allow": ["slack/read", "github/*"]},
            {"match": {}, "deny": ["slack/invite", "slack/post"]},
        ]
        assert desk["budgets"] == {"per_tool": limits}
        assert "overrides" not in desk

        # A save after it brings nothing a second time.
        self._save(auth_client, ["github", "slack"])
        assert self._desk(user.organization) == desk

    def test_a_connector_that_comes_in_later_brings_it_too(self, auth_client, user):
        self._seed(
            user.organization,
            self.BUNDLE,
            slack={
                "tools": {"exclude": ["slack/ban"]},
                "access": {"rules": [{"match": {}, "deny": ["slack/invite"]}]},
                "budgets": {"per_tool": {"slack/a": {"rpm": 0}}},
            },
        )
        self._save(auth_client, ["github", "slack"])
        desk = self._desk(user.organization)
        allowed, denied = self.BUNDLE["access"]["rules"]
        assert desk == {
            **self.BUNDLE,
            "members": ["github", "slack"],
            # The list of the bundle stays, and the new one's tools join it.
            "tools": {
                "include": ["github/*", "slack/*"],
                "exclude": ["github/delete_repo", "slack/ban"],
            },
            "access": {
                **self.BUNDLE["access"],
                "rules": [
                    allowed,
                    {**denied, "deny": ["github/secrets", "slack/invite"]},
                ],
            },
            "budgets": {
                **self.BUNDLE["budgets"],
                "per_tool": {
                    "github/read": {"rpm": 5},
                    "slack/a": {"rpm": 0},
                },
            },
        }

    def test_a_description_nobody_wrote_follows_the_connectors(self, auth_client, user):
        self._seed(user.organization)
        first = self._save(auth_client)
        assert first["description"] == "Virtual MCP bundle composing github"
        assert first["mode"] == "search"
        assert first["title"] == "desk"
        second = self._save(auth_client, ["github", "slack"])
        assert second["description"] == "Virtual MCP bundle composing github, slack"

    def test_a_member_written_with_an_account_stays(self, auth_client, user):
        self._seed(user.organization, {**self.BUNDLE, "members": ["github@work"]})
        self._save(auth_client, ["github@work"])
        assert self._desk(user.organization)["members"] == ["github@work"]
        # Without the account its tools would open beside it.
        both = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {"slug": "desk", "connectors": ["github@work", "github"]},
            format="json",
        )
        assert both.status_code == 409, both.json()
        assert both.json()["code"] == "bundle_connector_twice"
        assert "github@work" in both.json()["message"]
        assert self._desk(user.organization)["members"] == ["github@work"]

    @pytest.mark.parametrize("member", ["gone", "gone@work"])
    @pytest.mark.parametrize("others", [[], ["slack"]])
    def test_a_bundle_whose_connectors_are_gone_needs_connected_ones(
        self, auth_client, user, member, others
    ):
        self._seed(user.organization, {**self.BUNDLE, "members": [member]})
        response = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {"slug": "desk", "connectors": [member, *others]},
            format="json",
        )
        assert response.status_code == 409, response.json()
        assert response.json()["code"] == "bundle_connector_not_connected"
        assert member in str(response.json())
        assert self._desk(user.organization)["members"] == [member]
