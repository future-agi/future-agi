"""Coverage for the gateway MCP sub-actions and the analytics guardrail endpoints."""

from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from agentcc.models import AgentccRequestLog
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import clear_last_bulk_sync, remember_last_bulk_sync
from agentcc.services.gateway_client import GatewayClientError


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
        self, mock_client, auth_client, gateway_id, user, enabled
    ):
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
        server = {"transport": "http", "url": "https://catalog.invalid/mcp"}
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
        assert status["enabled"] is False  # saving a server does not enable MCP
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
