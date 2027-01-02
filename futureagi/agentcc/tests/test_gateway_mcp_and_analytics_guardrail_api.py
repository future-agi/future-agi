"""Coverage for the gateway MCP sub-actions and the analytics guardrail endpoints."""

import datetime
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from agentcc import mcp_features
from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import clear_last_bulk_sync, remember_last_bulk_sync
from agentcc.services.gateway_client import GatewayClientError
from tfc.constants.levels import Level


@pytest.fixture
def gateway_id():
    return "default"


@pytest.mark.integration
@pytest.mark.api
class TestGatewayMCPStatus:
    def test_mcp_status_returns_disabled_when_no_servers(
        self, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={},
        )

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-status/")
        assert response.status_code == 200
        assert response.json()["result"]["enabled"] is False

    def test_mcp_status_returns_no_servers_after_saving_null_map(
        self, auth_client, gateway_id
    ):
        with patch("agentcc.services.gateway_client.GatewayClient._request"):
            saved = auth_client.post(
                "/agentcc/org-configs/",
                {"mcp": {"enabled": True, "servers": None}},
                format="json",
            )
        assert saved.status_code == 200, saved.json()
        assert saved.json()["result"]["mcp"]["servers"] is None

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-status/")
        assert response.status_code == 200
        assert response.json()["result"]["enabled"] is True
        assert response.json()["result"]["servers"] == []

    @pytest.mark.parametrize("enabled", [True, False])
    @patch("agentcc.views.gateway.get_gateway_client")
    def test_mcp_status_only_reports_this_orgs_configuration(
        self, mock_client, auth_client, gateway_id, user, monkeypatch, enabled
    ):
        # On by default only when self-hosted: set them, so the answer does not
        # depend on the environment the tests run in.
        monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
        monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
        monkeypatch.setenv(mcp_features.CLIENT_OAUTH, "true")
        monkeypatch.setenv(mcp_features.K2_APPS, "true")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=Organization.objects.create(name="Peer organization"),
            version=1,
            is_active=True,
            mcp={"servers": {"peer-only": {"url": "https://peer.invalid"}}},
        )
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={"enabled": enabled, "servers": {"server-a": {"url": "http://mcp"}}},
        )

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-status/")
        assert response.status_code == 200
        assert response.json()["result"] == {
            "enabled": enabled,
            "sessions": 0,
            "tools": 0,
            "resources": 0,
            "prompts": 0,
            "servers": [{"id": "server-a", "status": "configured"}],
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
            "reason": "gateway_unreachable",
        }
        mock_client.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestGatewayMCPTools:
    def test_mcp_tools_empty_when_no_configured_servers(
        self, auth_client, gateway_id, user
    ):
        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-tools/")
        assert response.status_code == 200
        assert response.json()["result"] == []

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_mcp_tools_empty_when_mcp_disabled_does_not_call_gateway(
        self, mock_client, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": False,
                "servers": {"docs": {"url": "https://docs.example/mcp"}},
            },
        )

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-tools/")
        assert response.status_code == 200
        assert response.json()["result"] == []
        mock_client.assert_not_called()

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_fetches_org_scoped_tools_and_filters_to_org_servers(
        self, gateway_request, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {
                    "aws-knowledge": {
                        "url": "https://knowledge.example/mcp",
                        "transport": "http",
                    },
                    "docs": {"url": "https://docs.example/mcp", "transport": "http"},
                },
            },
        )
        gateway_request.return_value = {
            "tools": [
                {
                    "name": "aws-knowledge__list_regions",
                    "server_id": "aws-knowledge",
                    "upstream_name": "list_regions",
                    "annotations": {"readOnlyHint": True},
                },
                {
                    "name": "docs__search_docs",
                    "server_id": "docs",
                    "upstream_name": "search_docs",
                    "annotations": {"readOnlyHint": True},
                },
                {
                    "name": "foreign__drop_table",
                    "server_id": "foreign",
                    "upstream_name": "drop_table",
                },
            ]
        }

        response = auth_client.get(
            f"/agentcc/gateways/{gateway_id}/mcp-tools/?vs=vs_research"
        )
        assert response.status_code == 200
        gateway_request.assert_called_once_with(
            "GET",
            "/-/mcp/tools",
            params={"org_id": str(user.organization_id), "vs": "vs_research"},
        )
        tools = response.json()["result"]
        assert [t["name"] for t in tools] == [
            "aws-knowledge__list_regions",
            "docs__search_docs",
        ]

    @staticmethod
    def _save_docs_server(user):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {"docs": {"url": "https://docs.example/mcp"}},
            },
        )

    @staticmethod
    def _stored_call(organization, event_id, **fields):
        return AgentccToolCall.objects.create(
            organization=organization,
            event_id=event_id,
            tool_call_id=event_id,
            **{
                "server_id": "docs",
                # A virtual server may expose the tool under another name.
                "tool": "handbook__search",
                "upstream_tool": "search_docs",
                "outcome": "success",
                "dispatched": True,
                "latency_ms": 100,
                "started_at": timezone.now(),
                **fields,
            },
        )

    # Two tools as the gateway lists them now, and one as an older gateway
    # does, without the name the server gave it.
    _DOCS_TOOLS = {
        "tools": [
            {
                "name": "docs__search_docs",
                "server_id": "docs",
                "upstream_name": "search_docs",
                "quarantined": False,
            },
            {
                "name": "docs__read_page",
                "server_id": "docs",
                "upstream_name": "read_page",
                "quarantined": False,
            },
            {"name": "docs__older", "server_id": "docs"},
        ]
    }

    def _read_stats(self, auth_client, gateway_id):
        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-tools/")
        assert response.status_code == 200
        return {tool["name"]: tool.get("stats") for tool in response.json()["result"]}

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_carry_each_tools_stored_calls(
        self, gateway_request, auth_client, gateway_id, user
    ):
        self._save_docs_server(user)
        gateway_request.return_value = self._DOCS_TOOLS
        org = user.organization
        self._stored_call(org, "own", user_id=str(user.pk))
        self._stored_call(
            org, "failed", user_id="colleague", outcome="error", latency_ms=200
        )
        last = self._stored_call(
            org, "denied", outcome="denied", dispatched=False, latency_ms=1
        )
        # Not this organization's, not of the last 30 days, not a saved server.
        peer = Organization.objects.create(name="Peer organization")
        self._stored_call(peer, "peer")
        self._stored_call(
            org, "old", started_at=timezone.now() - datetime.timedelta(days=31)
        )
        self._stored_call(org, "removed", server_id="removed-server")

        with CaptureQueriesContext(connection) as queries:
            stats = self._read_stats(auth_client, gateway_id)

        assert stats["docs__search_docs"] == {
            "call_count": 3,
            "error_count": 1,
            "denied_count": 1,
            "avg_latency_ms": 150.0,
            "error_rate": 0.3333,
            "last_called": last.started_at.isoformat(),
            "window_days": 30,
        }
        assert stats["docs__read_page"]["call_count"] == 0
        assert stats["docs__read_page"]["last_called"] is None
        # Not known is not zero.
        assert stats["docs__older"] is None
        reads = [q for q in queries if "agentcc_tool_call" in q["sql"]]
        assert len(reads) == 1

    @pytest.mark.parametrize("reader", ["member", "viewer", "workspace key"])
    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_count_only_the_calls_the_reader_may_see(
        self, gateway_request, auth_client, gateway_id, user, reader
    ):
        self._save_docs_server(user)
        gateway_request.return_value = self._DOCS_TOOLS
        self._stored_call(user.organization, "own", user_id=str(user.pk))
        self._stored_call(user.organization, "colleague", user_id="colleague")
        if reader != "workspace key":
            OrganizationMembership.no_workspace_objects.filter(
                organization=user.organization, user=user
            ).update(level=Level.MEMBER if reader == "member" else Level.VIEWER)

        with patch(
            "agentcc.views.gateway._is_workspace_bound_key",
            return_value=reader == "workspace key",
        ):
            stats = self._read_stats(auth_client, gateway_id)

        assert stats["docs__search_docs"]["call_count"] == 1

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_are_listed_without_stats_that_are_not_known(
        self, gateway_request, auth_client, gateway_id, user, settings
    ):
        self._save_docs_server(user)
        gateway_request.return_value = self._DOCS_TOOLS
        self._stored_call(user.organization, "own", user_id=str(user.pk))
        nothing = dict.fromkeys(("docs__search_docs", "docs__read_page", "docs__older"))

        with patch(
            "agentcc.services.mcp_tool_stats._usage",
            side_effect=OperationalError(
                "canceling statement due to statement timeout"
            ),
        ):
            assert self._read_stats(auth_client, gateway_id) == nothing

        settings.AGENTCC_MCP_TOOL_CALLS_ENABLED = False
        assert self._read_stats(auth_client, gateway_id) == nothing

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_org_not_found_returns_empty_list(
        self, gateway_request, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {"docs": {"url": "https://docs.example/mcp"}},
            },
        )
        gateway_request.side_effect = GatewayClientError(
            "no MCP configuration for this org_id",
            status_code=404,
            error_code="org_not_found",
        )

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-tools/")
        assert response.status_code == 200
        assert response.json()["result"] == []

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_virtual_server_not_found_returns_404(
        self, gateway_request, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {"docs": {"url": "https://docs.example/mcp"}},
            },
        )
        gateway_request.side_effect = GatewayClientError(
            "virtual server not found",
            status_code=404,
            error_code="virtual_server_not_found",
        )

        response = auth_client.get(
            f"/agentcc/gateways/{gateway_id}/mcp-tools/?vs=vs_missing"
        )
        assert response.status_code == 404
        assert response.json()["code"] == "virtual_server_not_found"

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_gateway_404_without_org_code_maps_disabled(
        self, gateway_request, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {"docs": {"url": "https://docs.example/mcp"}},
            },
        )
        gateway_request.side_effect = GatewayClientError(
            "Gateway returned 404: 404 page not found",
            status_code=404,
            error_code=None,
        )

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-tools/")
        assert response.status_code == 404
        assert response.json()["code"] == "gateway_mcp_disabled"

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_mcp_tools_gateway_unavailable_returns_503(
        self, gateway_request, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {"docs": {"url": "https://docs.example/mcp"}},
            },
        )
        gateway_request.side_effect = GatewayClientError(
            "Cannot connect to gateway at http://agentcc-gateway:8080/-/mcp/tools: secret-detail"
        )

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-tools/")
        assert response.status_code == 503
        assert "secret-detail" not in response.content.decode()


def _org_with_servers(organization, *servers, enabled=True):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": enabled,
            "servers": {
                name: {"url": f"https://{name}.example/mcp"} for name in servers
            },
        },
    )


LISTS = {
    "resources": [
        {"uri": "file:///guide", "ref": "mcp://docs/file:///guide", "name": "Guide"},
        {"uri": "file:///guide", "ref": "mcp://wiki/file:///guide", "name": "Guide"},
    ],
    "prompts": [
        {"name": "greet", "ref": "docs__greet"},
        {"name": "greet", "ref": "wiki__greet", "arguments": [{"name": "who"}]},
    ],
}


FIELD = {"resources": "uri", "prompts": "name"}


def _open(client, gateway_id, kind, wanted):
    path = {"resources": "mcp-resources/read", "prompts": "mcp-prompts/get"}[kind]
    response = client.post(
        f"/agentcc/gateways/{gateway_id}/{path}/", {FIELD[kind]: wanted}, format="json"
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("kind", ["resources", "prompts"])
class TestGatewayMCPResourcesAndPrompts:
    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_each_organization_gets_what_its_own_servers_list(
        self, gateway_request, auth_client, gateway_id, user, kind
    ):
        """Two organizations with servers of the same name: the gateway is asked for
        one of them, and an item of a server it does not have is left out."""
        peer = Organization.objects.create(name="Peer organization")
        _org_with_servers(peer, "docs", "peer-only")
        _org_with_servers(user.organization, "docs", "wiki")
        docs, wiki = LISTS[kind]
        answers = {
            str(user.organization_id): [
                {**docs, "server_id": "docs"},
                {**wiki, "server_id": "wiki"},
                {**docs, "server_id": "peer-only"},
            ],
            str(peer.pk): [{**docs, "server_id": "docs", "description": "Private"}],
        }
        gateway_request.side_effect = lambda method, path, params: {
            kind: answers[params["org_id"]]
        }

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-{kind}/")
        assert response.status_code == 200, response.content
        assert response.json()["result"] == answers[str(user.organization_id)][:2]
        gateway_request.assert_called_once_with(
            "GET", f"/-/mcp/{kind}", params={"org_id": str(user.organization_id)}
        )

    @pytest.mark.parametrize("servers", [(), ("docs",)], ids=["no servers", "MCP off"])
    @patch("agentcc.views.gateway.get_gateway_client")
    def test_nothing_is_asked_without_a_server_or_with_mcp_off(
        self, mock_client, auth_client, gateway_id, user, kind, servers
    ):
        _org_with_servers(user.organization, *servers, enabled=not servers)
        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-{kind}/")
        assert response.status_code == 200
        assert response.json()["result"] == []
        mock_client.assert_not_called()

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_a_gateway_that_does_not_answer_is_no_empty_list(
        self, gateway_request, auth_client, gateway_id, user, kind
    ):
        _org_with_servers(user.organization, "docs")
        gateway_request.side_effect = GatewayClientError("at http://gateway:8080: x")
        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/mcp-{kind}/")
        assert response.status_code == 503
        assert f"MCP {kind} are currently unavailable" in response.json()["message"]
        assert "gateway:8080" not in response.content.decode()

    @pytest.mark.parametrize(
        ("rule", "code", "says"),
        [
            ("access.default", "mcp_access_default_deny", "MCP access default"),
            ("access.rules[0]", "mcp_access_denied", "(access.rules[0])"),
            ("virtual_server.members", "mcp_item_not_served", "doesn't have this"),
            ("virtual_server.naming", "mcp_item_not_served", "has flat names"),
            ("virtual_server.same_name", "mcp_item_not_served", "for the gateway"),
            ("virtual_server.account_label", "mcp_item_not_served", "account label"),
            ("", None, "Resource not found"),
        ],
    )
    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_a_refused_one_names_the_setting(
        self, gateway_request, auth_client, gateway_id, kind, rule, code, says
    ):
        answer = {"error": "Resource not found", "code": "not_found", "rule": rule}
        gateway_request.return_value = answer
        result = _open(auth_client, gateway_id, kind, LISTS[kind][0]["ref"])
        assert says in result["error"]
        assert result["code"] == (code or "not_found")

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_an_item_of_a_connector_goes_through_its_own_virtual_server(
        self, gateway_request, auth_client, gateway_id, user, kind
    ):
        """As Try a tool does. Any other item names no virtual server."""
        own = {"id": "vs_01M5FQ2V9W0KXH6ZJ3E4R7T8NA", "members": ["shelf"]}
        config = _org_with_servers(user.organization, "docs", "shelf")
        config.mcp["servers"]["shelf"]["catalog_ref"] = "shelf/shelf-mcp@1.0.0"
        config.mcp["virtual_servers"] = {"shelf": own}
        config.save(update_fields=["mcp"])
        field = FIELD[kind]
        docs, shelf = (
            {field: name, "ref": f"{server}/{name}", "server_id": server}
            for server, name in (("docs", "guide"), ("shelf", "leads"))
        )
        opened = []

        def answer(method, path, params=None, json_body=None):
            if method == "GET":
                assert params == {"org_id": str(user.organization_id)}
                return {kind: [docs, shelf]}
            opened.append(json_body)
            return {"contents": []}

        gateway_request.side_effect = answer
        for wanted, vs in (
            (shelf["ref"], own["id"]),
            (shelf[field], own["id"]),
            (docs["ref"], None),
            ("elsewhere", None),
        ):
            assert "error" not in _open(auth_client, gateway_id, kind, wanted)
            sent = opened.pop()
            assert (sent[field], sent.get("vs")) == (wanted, vs)

        # What it leaves out is not laid on the organization's default one.
        gateway_request.side_effect = lambda method, *args, **kwargs: (
            {kind: [docs, shelf]}
            if method == "GET"
            else {"code": "prompt_not_found", "rule": "virtual_server.naming"}
        )
        for wanted, where in (
            (shelf["ref"], "This connector's own virtual server has flat names"),
            (docs["ref"], "Your organization's default virtual server has flat"),
        ):
            told = _open(auth_client, gateway_id, kind, wanted)["error"]
            assert told.startswith(where)

        # Without it the connector's rules would not apply.
        config.mcp["virtual_servers"] = {}
        config.save(update_fields=["mcp"])
        refused = _open(auth_client, gateway_id, kind, shelf["ref"])
        assert refused["code"] == "mcp_connector_rules_missing"
        assert "add it again" in refused["error"] and not opened

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_the_list_is_not_asked_for_without_a_connector(
        self, gateway_request, auth_client, gateway_id, user, kind
    ):
        _org_with_servers(user.organization, "docs")
        gateway_request.return_value = {"contents": []}
        _open(auth_client, gateway_id, kind, LISTS[kind][0]["ref"])
        gateway_request.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
class TestGatewayMCPUpdates:
    @pytest.fixture(autouse=True)
    def _bulk_served(self, user):
        remember_last_bulk_sync([user.organization_id])
        yield
        clear_last_bulk_sync()

    @pytest.mark.parametrize("synced", [True, False])
    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_save_and_reload_are_not_connections(
        self, gateway_request, auth_client, gateway_id, user, synced
    ):
        # Stub only the gateway HTTP boundary. Exercise the same validation,
        # config version and push serialization used by the dashboard.
        if not synced:
            gateway_request.side_effect = GatewayClientError("gateway unavailable")
        base = f"/agentcc/gateways/{gateway_id}"
        # A server that is itself switched off, so MCP stays off as well.
        server = {
            "transport": "http",
            "url": "https://catalog.invalid/mcp",
            "enabled": False,
        }
        response = auth_client.post(
            f"{base}/update-mcp-server/",
            {"server_id": "qa-catalog", "config": server},
            format="json",
        )
        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        assert result["config_saved"] is True
        assert result["gateway_synced"] is synced
        assert result["connection_state"] == "not_attempted"
        assert ("gateway_warning" in result) == (not synced)
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        assert active.version == result["version"]
        assert active.mcp["servers"]["qa-catalog"] == server

        reloaded = auth_client.post(f"{base}/reload/", {}, format="json")
        assert reloaded.status_code == 200
        assert reloaded.json()["result"]["gateway_synced"] is synced
        status = auth_client.get(f"{base}/mcp-status/").json()["result"]
        assert status["enabled"] is False
        assert status["servers"] == [{"id": "qa-catalog", "status": "configured"}]
        for section in ("tools", "resources", "prompts"):
            listing = auth_client.get(f"{base}/mcp-{section}/")
            assert listing.status_code == 200
            assert listing.json()["result"] == []
        test = auth_client.post(
            f"{base}/test-mcp-tool/",
            {"name": "qa-catalog_ping", "arguments": {}},
            format="json",
        )
        assert test.status_code == 400
        assert test.json()["code"] == "mcp_off_for_organization"
        # Neither a matching server name nor knowledge of a tool name permits
        # reading or dispatching into the operator's startup catalog.
        # mcp-status probes GET /-/config once for runtime capability flags;
        # only update-mcp-server and reload push the org config.
        put_calls = [
            call for call in gateway_request.call_args_list if call.args[0] == "PUT"
        ]
        probe_calls = [
            call for call in gateway_request.call_args_list if call.args[0] != "PUT"
        ]
        assert len(put_calls) == 2
        for call in put_calls:
            assert call.args == ("PUT", f"/-/orgs/{user.organization_id}/config")
            assert call.kwargs["json_body"]["mcp"]["servers"]["qa-catalog"] == server
        assert [call.args for call in probe_calls] == [("GET", "/-/config")]

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_remove_mcp_server_strips_server(
        self, mock_push, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={"servers": {"server-a": {"url": "http://mcp"}}},
        )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/remove-mcp-server/",
            {"server_id": "server-a"},
            format="json",
        )
        assert response.status_code == 200, response.json()
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        assert "server-a" not in (active.mcp or {}).get("servers", {})

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_mcp_guardrails_writes_config(
        self, mock_push, auth_client, gateway_id, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization, version=1, is_active=True
        )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-mcp-guardrails/",
            {"config": {"enabled": True, "blocked_tools": ["shell"]}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=user.organization, is_active=True, deleted=False
        )
        assert (active.mcp or {}).get("guardrails") == {
            "enabled": True,
            "blocked_tools": ["shell"],
        }


@pytest.mark.integration
@pytest.mark.api
class TestGatewayMCPTest:
    def test_test_mcp_tool_rejects_missing_tool_name(self, auth_client, gateway_id):
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/test-mcp-tool/",
            {},
            format="json",
        )
        assert response.status_code == 400


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsGuardrail:
    def test_guardrail_overview_pins_kpi_keys(self, auth_client):
        response = auth_client.get("/agentcc/analytics/guardrail-overview/")
        assert response.status_code == 200
        result = response.json()["result"]
        # Pin the KPI keys the FE renders; if the helper drops one, this
        # test flips red instead of the FE rendering blank cards.
        assert isinstance(result, dict)
        assert "total_requests" in result

    @pytest.mark.parametrize(
        ("latencies", "average"),
        [([], None), ([None], None), ([0], 0.0), ([10, None, 20], 15.0)],
        ids=["no-check", "not-timed", "timed-at-zero", "timed"],
    )
    def test_guardrail_latency_is_null_when_nothing_was_timed(
        self, auth_client, user, latencies, average
    ):
        checks = [
            {"name": "pii-detection", "action": "block"}
            | ({} if latency is None else {"latency_ms": latency})
            for latency in latencies
        ]
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            request_id="guardrail-latency",
            started_at=timezone.now(),
            guardrail_triggered=bool(checks),
            guardrail_results=checks,
        )
        response = auth_client.get("/agentcc/analytics/guardrail-overview/")
        assert response.status_code == 200
        assert response.json()["result"]["avg_guardrail_latency_ms"] == average

        response = auth_client.get("/agentcc/analytics/guardrail-rules/")
        assert response.status_code == 200
        rules = response.json()["result"]["rules"]
        assert [rule["avg_latency_ms"] for rule in rules] == [average] * bool(checks)

    def test_a_note_beside_a_match_is_no_trigger(self, auth_client, user):
        logged = {"action": "log", "outcome": "logged"}
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            request_id="guardrail-note",
            started_at=timezone.now(),
            guardrail_triggered=True,
            guardrail_results=[
                {"name": "listed-models", "mode": "monitor", **logged},
                {"name": "listed-models", "mode": "monitor", **logged},
                {"name": "warned", "mode": "enforce", "action": "warn"},
                {"name": "only-logs", "mode": "enforce", **logged},
                {
                    "name": "watched",
                    "mode": "monitor",
                    "action": "log",
                    "outcome": "would_block",
                    "would_action": "block",
                },
            ],
        )
        response = auth_client.get("/agentcc/analytics/guardrail-rules/")
        assert response.status_code == 200
        rules = response.json()["result"]["rules"]
        assert {rule["rule"]: rule["trigger_count"] for rule in rules} == {
            "warned": 1,
            "only-logs": 1,
            "watched": 1,
        }
        response = auth_client.get("/agentcc/analytics/guardrail-overview/")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["top_triggered_rule"] != "listed-models"
        assert result["guardrail_triggered"] == 1

    def test_guardrail_rules_pins_top_level_shape(self, auth_client):
        response = auth_client.get("/agentcc/analytics/guardrail-rules/")
        assert response.status_code == 200
        result = response.json()["result"]
        # get_guardrail_rules returns a dict aggregate; a list would indicate
        # a shape regression the FE cannot parse.
        assert isinstance(result, dict)

    def test_guardrail_trends_pins_series_keys(self, auth_client):
        response = auth_client.get("/agentcc/analytics/guardrail-trends/")
        assert response.status_code == 200
        result = response.json()["result"]
        assert isinstance(result, dict)
        assert "granularity" in result and "series" in result

    def test_guardrail_overview_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/analytics/guardrail-overview/")
        assert response.status_code in (401, 403)

    def test_guardrail_overview_counts_non_denied_mcp_tool_calls_in_denominator(
        self, auth_client, user
    ):
        from django.utils import timezone

        from agentcc.models import AgentccRequestLog, AgentccToolCall

        now = timezone.now()
        org = user.organization
        # 4 succeeded tool calls (only in AgentccToolCall) + 3 denied tool calls
        # (projected into AgentccRequestLog, 2 of them guardrail blocks).
        for idx in range(4):
            AgentccToolCall.objects.create(
                organization=org,
                event_id=f"tc-ok-{idx}",
                tool_call_id=f"tc-ok-{idx}",
                started_at=now,
                outcome=AgentccToolCall.Outcome.SUCCESS,
                tool="search",
            )
        for idx, triggered in enumerate((False, True, True)):
            AgentccToolCall.objects.create(
                organization=org,
                event_id=f"tc-denied-{idx}",
                tool_call_id=f"tc-denied-{idx}",
                started_at=now,
                outcome=AgentccToolCall.Outcome.DENIED,
                tool="search",
            )
            AgentccRequestLog.no_workspace_objects.create(
                organization=org,
                request_id=f"mcp_tc-denied-{idx}",
                provider="mcp",
                started_at=now,
                is_error=True,
                guardrail_triggered=triggered,
                guardrail_results=(
                    [{"name": "pii", "action": "block"}] if triggered else []
                ),
            )

        response = auth_client.get("/agentcc/analytics/guardrail-overview/")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["total_requests"] == 7
        assert result["guardrail_triggered"] == 2
        assert result["trigger_rate"] == pytest.approx(28.57, abs=0.01)

    def test_guardrail_overview_model_only_org_unchanged(self, auth_client, user):
        from django.utils import timezone

        from agentcc.models import AgentccRequestLog

        now = timezone.now()
        org = user.organization
        for idx in range(4):
            AgentccRequestLog.no_workspace_objects.create(
                organization=org,
                request_id=f"llm-req-{idx}",
                provider="openai",
                model="gpt-4o",
                started_at=now,
                guardrail_triggered=(idx == 0),
                guardrail_results=(
                    [{"name": "pii", "action": "block"}] if idx == 0 else []
                ),
            )

        response = auth_client.get("/agentcc/analytics/guardrail-overview/")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["total_requests"] == 4
        assert result["guardrail_triggered"] == 1
        assert result["trigger_rate"] == 25.0
