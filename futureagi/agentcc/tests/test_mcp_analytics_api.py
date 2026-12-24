"""End-to-end and isolation tests for AgentCC MCP tool-call ingestion and analytics."""

import math
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccToolCall,
)
from agentcc.serializers.mcp_analytics import MCPAnalyticsResponseSerializer
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.views.mcp_analytics import _build_time_buckets
from tfc.constants.levels import Level


def _nearest_rank_p95(latencies: list[int]) -> int:
    ordered = sorted(latencies)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


def _tool_call_record(
    *,
    event_id: str,
    org_id: str,
    started_at: datetime,
    server_id: str = "slack",
    tool: str = "post_message",
    outcome: str = "success",
    latency_ms: int = 100,
    api_key_id: str = "",
    user_id: str = "",
    virtual_server_id: str = "",
    gateway_id: str = "",
    billing_mode: str = "byok",
    credential_type: str = "oauth2",
    credential_source: str = "personal",
    billed_cost_micros: int = 0,
    client_id: str = "desktop-mcp",
    denied_by: str = "",
    error_code: str = "",
):
    record = {
        "v": 1,
        "kind": "tool_call",
        "event_id": event_id,
        "tool_call_id": event_id,
        "org_id": org_id,
        "started_at": started_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "server_id": server_id,
        "virtual_server_id": virtual_server_id,
        "tool": tool,
        "outcome": outcome,
        "is_error": outcome in {"error", "is_error"},
        "latency_ms": latency_ms,
        "api_key_id": api_key_id,
        "user_id": user_id,
        "client_id": client_id,
        "billing_mode": billing_mode,
        "credential_type": credential_type,
        "credential_source": credential_source,
        "billed_cost_micros": billed_cost_micros,
        "denied_by": denied_by,
        "error_code": error_code,
    }
    if gateway_id:
        record["gateway_id"] = gateway_id
    return record


@pytest.mark.integration
@pytest.mark.api
class TestMCPAnalyticsWebhookAndPayloads:
    def test_webhook_ingests_tool_calls_buckets_p95_clients_spend_and_scope_counts(
        self, auth_client, api_client, organization, workspace, user
    ):
        now = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)
        org_id = str(organization.id)

        AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            gateway_key_id="gw_key_alpha",
            key_prefix="fai_alpha",
            name="Alpha Agent Key",
            owner="alpha-team",
        )

        # 20 calls across 3 distinct days with controlled latencies so nearest-rank p95
        # differs from p50 and from max(latencies).
        latencies = [
            10 * (i + 1) for i in range(20)
        ]  # 10..200; ceil(0.95*20)=19 => 190ms
        batch_logs = [
            {
                "request_id": "req-log-mixed-1",
                "model": "gpt-4o-mini",
                "provider": "openai",
                "latency_ms": 45,
                "status_code": 200,
                "metadata": {"org_id": org_id},
            }
        ]
        for idx, lat in enumerate(latencies):
            day_offset = idx % 3
            started = now - timedelta(days=day_offset, hours=idx % 2)
            if idx == 18:
                outcome, denied_by, err_code = "denied", "policy", "tool_call_blocked"
            elif idx == 19:
                outcome, denied_by, err_code = "error", "", "upstream_timeout"
            else:
                outcome, denied_by, err_code = "success", "", ""

            is_managed = idx < 6
            batch_logs.append(
                _tool_call_record(
                    event_id=f"tc_evt_{idx}",
                    org_id=org_id,
                    started_at=started,
                    server_id="github" if idx % 2 == 0 else "slack",
                    tool="create_issue" if idx % 2 == 0 else "post_message",
                    outcome=outcome,
                    latency_ms=lat,
                    api_key_id="gw_key_alpha",
                    user_id=str(user.id),
                    billing_mode="managed" if is_managed else "byok",
                    credential_type="managed_oauth" if is_managed else "oauth2",
                    credential_source="workspace" if is_managed else "personal",
                    billed_cost_micros=250_000 if is_managed else 50_000,
                    client_id="cursor" if idx < 12 else "desktop-mcp",
                    denied_by=denied_by,
                    error_code=err_code,
                )
            )

        with (
            patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "wh-secret"),
            patch(
                "agentcc.services.mcp_tool_call_ingestion._settle_managed_tool_calls"
            ),
        ):
            wh_resp = api_client.post(
                "/agentcc/webhook/logs/",
                {"logs": batch_logs},
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            assert wh_resp.status_code == status.HTTP_200_OK
            assert wh_resp.json()["result"]["ingested"] == 21

            # Replay of the exact same webhook batch must be idempotent.
            replay_resp = api_client.post(
                "/agentcc/webhook/logs/",
                {"logs": batch_logs},
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            assert replay_resp.status_code == status.HTTP_200_OK
            assert replay_resp.json()["result"]["ingested"] == 0

        assert AgentccToolCall.objects.filter(organization=organization).count() == 20
        # Denied call projects a content-free denial row into request logs.
        assert AgentccRequestLog.no_workspace_objects.filter(
            organization=organization, request_id="mcp_tc_evt_18"
        ).exists()

        with patch("agentcc.views.mcp_analytics.timezone.now", return_value=now):
            resp = auth_client.get(
                "/agentcc/mcp/analytics/", {"range": "7d", "scope": "all"}
            )
            assert resp.status_code == status.HTTP_200_OK
            data = resp.json()
            assert MCPAnalyticsResponseSerializer(data=data).is_valid(
                raise_exception=True
            )

            summary = data["summary"]
            assert summary["total_calls"] == 20
            assert summary["errors"] == 1
            assert summary["error_count"] == 1
            assert summary["guardrail_blocks"] == 1
            assert summary["p95_latency_ms"] == _nearest_rank_p95(latencies)
            assert summary["p95_latency_ms"] == 190
            assert summary["p50_latency_ms"] == 105
            assert summary["managed_oauth_calls"] == 6
            assert summary["byo_calls"] == 14
            # 6 * $0.25 + 14 * $0.05 = $1.50 + $0.70 = $2.20
            assert summary["estimated_spend_usd"] == pytest.approx(2.2, abs=1e-6)
            assert summary["unique_users"] == 1
            assert summary["unique_api_keys"] == 1
            assert summary["active_connectors"] == 2

            buckets = data["buckets"]
            assert len(buckets) == 7
            assert sum(b["total_calls"] for b in buckets) == 20
            assert sum(b["errors"] for b in buckets) == 1
            assert sum(b["guardrail_blocks"] for b in buckets) == 1
            non_empty_buckets = [b for b in buckets if b["total_calls"] > 0]
            assert len(non_empty_buckets) == 3
            assert all(b["p95_latency_ms"] > 0 for b in non_empty_buckets)

            clients = {c["client_id"]: c for c in data["top_clients"]}
            assert clients["cursor"]["calls"] == 12
            assert clients["desktop-mcp"]["calls"] == 8
            assert clients["desktop-mcp"]["p95_latency_ms"] == 200

            assert data["by_api_key"][0]["key_name"] == "Alpha Agent Key"
            assert data["by_api_key"][0]["key_prefix"] == "fai_alpha"
            assert data["by_user"][0]["email"] == user.email
            assert len(data["recent_calls"]) == 20

            # Scope filtering splits personal (14 BYO) vs workspace (6 managed).
            personal = auth_client.get(
                "/agentcc/mcp/analytics/", {"range": "7d", "scope": "personal"}
            )
            assert personal.status_code == status.HTTP_200_OK
            assert personal.json()["summary"]["total_calls"] == 14

            workspace_scope = auth_client.get(
                "/agentcc/mcp/analytics/", {"range": "7d", "scope": "workspace"}
            )
            assert workspace_scope.status_code == status.HTTP_200_OK
            assert workspace_scope.json()["summary"]["total_calls"] == 6

            # 24h range produces 24 hourly buckets and counts calls within
            # the last 24h.
            h24 = auth_client.get(
                "/agentcc/mcp/analytics/", {"range": "24h", "scope": "all"}
            )
            assert h24.status_code == status.HTTP_200_OK
            assert len(h24.json()["buckets"]) == 24
            assert (
                sum(b["total_calls"] for b in h24.json()["buckets"])
                == h24.json()["summary"]["total_calls"]
            )

    def test_per_gateway_and_virtual_server_routes_filter_distinct_traffic(
        self, auth_client, api_client, organization
    ):
        now = timezone.now()
        org_id = str(organization.id)

        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "virtual_servers": {
                    "server-a-slug": {"id": "vs-a"},
                    "server-b-slug": {"id": "vs-b"},
                },
            },
        )

        vs_a_latencies = [
            10,
            20,
            30,
            40,
            200,
        ]  # p95 nearest-rank = 200 (ceil(0.95*5)=5)
        vs_b_latencies = [10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 500]  # p95 = 500
        plain_latencies = [100, 150, 250]  # 3 plain /mcp calls

        records = []
        for idx, lat in enumerate(vs_a_latencies):
            records.append(
                _tool_call_record(
                    event_id=f"vsa_{idx}",
                    org_id=org_id,
                    started_at=now - timedelta(hours=idx),
                    server_id="github",
                    virtual_server_id="vs-a",
                    outcome="denied" if idx == 4 else "success",
                    denied_by="policy" if idx == 4 else "",
                    error_code="tool_call_blocked" if idx == 4 else "",
                    latency_ms=lat,
                )
            )
        for idx, lat in enumerate(vs_b_latencies):
            records.append(
                _tool_call_record(
                    event_id=f"vsb_{idx}",
                    org_id=org_id,
                    started_at=now - timedelta(hours=idx % 6),
                    server_id="slack",
                    virtual_server_id="vs-b",
                    latency_ms=lat,
                )
            )
        for idx, lat in enumerate(plain_latencies):
            records.append(
                _tool_call_record(
                    event_id=f"plain_{idx}",
                    org_id=org_id,
                    started_at=now - timedelta(minutes=idx * 10),
                    server_id="notion",
                    virtual_server_id="",
                    latency_ms=lat,
                )
            )

        assert ingest_request_logs(records) == 20

        # Physical gateway A vs physical gateway B posted via webhook gateway_id envelope.
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "wh-secret"):
            r_gw_x = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": "gw-physical-x",
                    "logs": [
                        _tool_call_record(
                            event_id="phys_x_1",
                            org_id=org_id,
                            started_at=now,
                            server_id="linear",
                            latency_ms=75,
                        )
                    ],
                },
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            r_gw_y = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": "gw-physical-y",
                    "logs": [
                        _tool_call_record(
                            event_id="phys_y_1",
                            org_id=org_id,
                            started_at=now,
                            server_id="jira",
                            latency_ms=320,
                        ),
                        _tool_call_record(
                            event_id="phys_y_2",
                            org_id=org_id,
                            started_at=now,
                            server_id="jira",
                            latency_ms=360,
                        ),
                    ],
                },
                format="json",
                HTTP_X_WEBHOOK_SECRET="wh-secret",
            )
            assert r_gw_x.status_code == status.HTTP_200_OK
            assert r_gw_y.status_code == status.HTTP_200_OK

        org_resp = auth_client.get("/agentcc/mcp/analytics/", {"range": "7d"})
        assert org_resp.status_code == status.HTTP_200_OK
        assert org_resp.json()["summary"]["total_calls"] == 23

        vs_a_resp = auth_client.get(
            "/agentcc/gateways/vs-a/mcp-analytics/", {"range": "7d"}
        )
        assert vs_a_resp.status_code == status.HTTP_200_OK
        vs_a_data = vs_a_resp.json()
        assert vs_a_data["gateway_id"] == "vs-a"
        assert vs_a_data["summary"]["total_calls"] == 5
        assert vs_a_data["summary"]["guardrail_blocks"] == 1
        assert vs_a_data["summary"]["p95_latency_ms"] == 200
        assert sum(b["total_calls"] for b in vs_a_data["buckets"]) == 5

        # Slug alias matches the same 5 calls as its virtual server ID.
        vs_slug_resp = auth_client.get(
            "/agentcc/gateways/server-a-slug/mcp-analytics", {"range": "7d"}
        )
        assert vs_slug_resp.status_code == status.HTTP_200_OK
        assert vs_slug_resp.json()["summary"]["total_calls"] == 5

        vs_b_resp = auth_client.get(
            "/agentcc/gateways/vs-b/mcp-analytics/", {"range": "7d"}
        )
        assert vs_b_resp.status_code == status.HTTP_200_OK
        vs_b_data = vs_b_resp.json()
        assert vs_b_data["summary"]["total_calls"] == 12
        assert vs_b_data["summary"]["p95_latency_ms"] == 500
        assert sum(b["total_calls"] for b in vs_b_data["buckets"]) == 12

        # Default gateway includes default virtual servers + plain /mcp calls (20),
        # while excluding separate physical gateways (gw-physical-x / gw-physical-y).
        default_resp = auth_client.get(
            "/agentcc/gateways/default/mcp-analytics/", {"range": "7d"}
        )
        assert default_resp.status_code == status.HTTP_200_OK
        assert default_resp.json()["summary"]["total_calls"] == 20

        # Physical gateway routes isolate strictly to their own gateway_id.
        px_resp = auth_client.get(
            "/agentcc/gateways/gw-physical-x/mcp-analytics/", {"range": "7d"}
        )
        py_resp = auth_client.get(
            "/agentcc/gateways/gw-physical-y/mcp-analytics/", {"range": "7d"}
        )
        assert px_resp.status_code == status.HTTP_200_OK
        assert px_resp.json()["summary"]["total_calls"] == 1
        assert px_resp.json()["summary"]["p95_latency_ms"] == 75
        assert py_resp.status_code == status.HTTP_200_OK
        assert py_resp.json()["summary"]["total_calls"] == 2
        assert py_resp.json()["summary"]["p95_latency_ms"] == 360

        unknown_resp = auth_client.get(
            "/agentcc/gateways/nonexistent-gw/mcp-analytics/", {"range": "7d"}
        )
        assert unknown_resp.status_code == status.HTTP_200_OK
        assert unknown_resp.json()["summary"]["total_calls"] == 0
        assert unknown_resp.json()["buckets"] == []

    def test_invalid_query_params_return_400(self, auth_client):
        bad_range = auth_client.get("/agentcc/mcp/analytics/", {"range": "999d"})
        assert bad_range.status_code == status.HTTP_400_BAD_REQUEST
        bad_scope = auth_client.get("/agentcc/mcp/analytics/", {"scope": "unknown"})
        assert bad_scope.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestMCPAnalyticsSecurityAndIsolation:
    def test_unauthenticated_and_non_member_are_refused(self, api_client, organization):
        unauth = api_client.get("/agentcc/mcp/analytics/")
        assert unauth.status_code == status.HTTP_401_UNAUTHORIZED

        unauth_gw = api_client.get("/agentcc/gateways/default/mcp-analytics/")
        assert unauth_gw.status_code == status.HTTP_401_UNAUTHORIZED

        other_org = Organization.objects.create(name="Other Org")
        outsider = User.objects.create_user(
            email="outsider-mcp@futureagi.com",
            password="testpassword123",
            name="Outsider",
            organization=other_org,
        )
        OrganizationMembership.objects.create(
            user=outsider, organization=other_org, level=Level.OWNER
        )

        client = APIClient()
        client.force_authenticate(user=outsider)
        from rest_framework.test import APIRequestFactory, force_authenticate

        from accounts.models.workspace import Workspace
        from agentcc.views.mcp_analytics import MCPAnalyticsView

        # Direct non-member in target organization context -> strict 403 refusal.
        factory = APIRequestFactory()
        req = factory.get("/agentcc/mcp/analytics/")
        force_authenticate(req, user=outsider)
        req.organization = organization
        forbidden_resp = MCPAnalyticsView.as_view()(req)
        assert forbidden_resp.status_code == status.HTTP_403_FORBIDDEN

        # Workspace belonging to another organization than request.organization -> 400 mismatch.
        other_ws = Workspace.objects.create(name="Other WS", organization=other_org)
        mismatch_req = factory.get("/agentcc/mcp/analytics/")
        force_authenticate(mismatch_req, user=outsider)
        mismatch_req.organization = organization
        mismatch_req.workspace = other_ws
        mismatch_resp = MCPAnalyticsView.as_view()(mismatch_req)
        assert mismatch_resp.status_code == status.HTTP_400_BAD_REQUEST

        # Normal HTTP request scoped to outsider org never sees target org's rows.
        resp = client.get(
            "/agentcc/mcp/analytics/",
            HTTP_X_ORGANIZATION_ID=str(organization.id),
        )
        assert resp.status_code in (status.HTTP_200_OK, status.HTTP_403_FORBIDDEN)
        if resp.status_code == status.HTTP_200_OK:
            assert resp.json()["summary"]["total_calls"] == 0

    def test_cross_org_calls_keys_and_users_never_leak(
        self, auth_client, organization, user
    ):
        now = timezone.now()
        peer_org = Organization.objects.create(name="Peer Secret Org")
        peer_user = User.objects.create_user(
            email="peer-secret@example.com",
            password="testpassword123",
            name="Peer Secret User",
            organization=peer_org,
        )
        OrganizationMembership.objects.create(
            user=peer_user, organization=peer_org, level=Level.OWNER
        )
        AgentccAPIKey.no_workspace_objects.create(
            organization=peer_org,
            gateway_key_id="gw_key_peer_secret",
            key_prefix="fai_peer",
            name="Peer Secret Key Name",
            owner="peer",
        )
        AgentccOrgConfig.no_workspace_objects.create(
            organization=peer_org,
            version=1,
            is_active=True,
            mcp={"virtual_servers": {"shared-gw": {"id": "vs-shared"}}},
        )

        ingest_request_logs(
            [
                _tool_call_record(
                    event_id="peer_evt_1",
                    org_id=str(peer_org.id),
                    started_at=now,
                    server_id="salesforce",
                    virtual_server_id="vs-shared",
                    gateway_id="gw-shared",
                    api_key_id="gw_key_peer_secret",
                    user_id=str(peer_user.id),
                    latency_ms=999,
                    billed_cost_micros=9_000_000,
                ),
                _tool_call_record(
                    event_id="caller_evt_1",
                    org_id=str(organization.id),
                    started_at=now,
                    server_id="slack",
                    virtual_server_id="vs-shared",
                    gateway_id="gw-shared",
                    user_id=str(user.id),
                    latency_ms=55,
                    billed_cost_micros=10_000,
                ),
            ]
        )

        resp = auth_client.get(
            "/agentcc/gateways/gw-shared/mcp-analytics/", {"range": "7d"}
        )
        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert body["summary"]["total_calls"] == 1
        assert body["summary"]["p95_latency_ms"] == 55
        assert body["summary"]["estimated_spend_usd"] == pytest.approx(0.01, abs=1e-6)
        raw_text = str(body)
        assert "peer-secret@example.com" not in raw_text
        assert "Peer Secret Key Name" not in raw_text
        assert "salesforce" not in raw_text

    def test_non_admin_member_sees_only_own_calls(self, organization, workspace, user):
        now = timezone.now()
        member = User.objects.create_user(
            email="member-only@futureagi.com",
            password="testpassword123",
            name="Member User",
            organization=organization,
        )
        OrganizationMembership.objects.create(
            user=member, organization=organization, level=Level.MEMBER
        )

        ingest_request_logs(
            [
                _tool_call_record(
                    event_id="admin_evt_1",
                    org_id=str(organization.id),
                    started_at=now,
                    server_id="github",
                    user_id=str(user.id),
                    latency_ms=420,
                ),
                _tool_call_record(
                    event_id="member_evt_1",
                    org_id=str(organization.id),
                    started_at=now,
                    server_id="slack",
                    user_id=str(member.id),
                    latency_ms=80,
                ),
            ]
        )

        member_client = APIClient()
        member_client.force_authenticate(user=member)
        resp = member_client.get("/agentcc/mcp/analytics/", {"range": "7d"})
        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert body["summary"]["total_calls"] == 1
        assert body["summary"]["p95_latency_ms"] == 80
        assert [u["user_id"] for u in body["by_user"]] == [str(member.id)]
        assert user.email not in str(body)

    def test_time_bucket_boundary_excludes_rows_before_first_slot(
        self, auth_client, organization
    ):
        fixed_now = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)
        # Direct helper test: rows before slots[0] or after slots[-1] are dropped,
        # never clamped into bucket 0 or the final bucket.
        helper_rows = [
            {
                "ts": datetime(2026, 12, 9, 16, 30, tzinfo=UTC),
                "is_success": True,
                "is_err": False,
                "is_block": False,
                "latency_ms": 50,
            },
            {
                "ts": datetime(2026, 12, 10, 0, 5, tzinfo=UTC),
                "is_success": True,
                "is_err": False,
                "is_block": False,
                "latency_ms": 60,
            },
            {
                "ts": datetime(2026, 12, 17, 1, 0, tzinfo=UTC),
                "is_success": True,
                "is_err": False,
                "is_block": False,
                "latency_ms": 70,
            },
        ]
        direct_buckets = _build_time_buckets(helper_rows, "7d", fixed_now)
        assert direct_buckets[0]["ts"] == "2026-12-10T00:00:00Z"
        assert direct_buckets[0]["total_calls"] == 1
        assert direct_buckets[-1]["total_calls"] == 0
        assert sum(b["total_calls"] for b in direct_buckets) == 1

        org_id = str(organization.id)
        records = [
            # now - 6d23h = 2026-12-09T16:30Z (< 7d slots[0] 2026-12-10T00:00Z)
            _tool_call_record(
                event_id="bnd_7d_before",
                org_id=org_id,
                started_at=datetime(2026, 12, 9, 16, 30, tzinfo=UTC),
                latency_ms=40,
            ),
            # Inside first 7d day slot: 2026-12-10T00:05Z
            _tool_call_record(
                event_id="bnd_7d_first",
                org_id=org_id,
                started_at=datetime(2026, 12, 10, 0, 5, tzinfo=UTC),
                latency_ms=75,
            ),
            # 15m before 24h slots[0] (2026-12-15T16:00Z): must not clamp into 16:00
            _tool_call_record(
                event_id="bnd_24h_before",
                org_id=org_id,
                started_at=datetime(2026, 12, 15, 15, 45, tzinfo=UTC),
                latency_ms=55,
            ),
            # Inside first 24h hour slot (2026-12-15T16:05Z)
            _tool_call_record(
                event_id="bnd_24h_first",
                org_id=org_id,
                started_at=datetime(2026, 12, 15, 16, 5, tzinfo=UTC),
                latency_ms=95,
            ),
        ]
        assert ingest_request_logs(records) == 4

        with patch("agentcc.views.mcp_analytics.timezone.now", return_value=fixed_now):
            r7 = auth_client.get("/agentcc/mcp/analytics/", {"range": "7d"})
            assert r7.status_code == status.HTTP_200_OK
            d7 = r7.json()
            assert d7["buckets"][0]["ts"] == "2026-12-10T00:00:00Z"
            assert d7["buckets"][0]["total_calls"] == 1
            assert d7["summary"]["total_calls"] == 3
            assert sum(b["total_calls"] for b in d7["buckets"]) == 3

            r24 = auth_client.get("/agentcc/mcp/analytics/", {"range": "24h"})
            assert r24.status_code == status.HTTP_200_OK
            d24 = r24.json()
            assert d24["buckets"][0]["ts"] == "2026-12-15T16:00:00Z"
            assert d24["buckets"][0]["total_calls"] == 1
            assert d24["summary"]["total_calls"] == 1
            assert sum(b["total_calls"] for b in d24["buckets"]) == 1

    def test_sql_aggregation_bounded_queries_ts_ms_fallback_and_guardrails(
        self, auth_client, organization
    ):
        now = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)

        rows = []
        for idx in range(56):
            rows.append(
                AgentccToolCall(
                    organization=organization,
                    event_id=f"sql_agg_{idx}",
                    tool_call_id=f"sql_agg_{idx}",
                    started_at=now - timedelta(minutes=idx + 10),
                    ts_ms=None,
                    server_id="github" if idx % 2 == 0 else "slack",
                    tool="create_issue" if idx % 2 == 0 else "post_message",
                    outcome="success",
                    latency_ms=10 * ((idx % 10) + 1),
                    client_id="cursor" if idx < 30 else "vscode-mcp",
                )
            )

        # Row with started_at=None using ts_ms fallback + guardrail action block
        rows.append(
            AgentccToolCall(
                organization=organization,
                event_id="sql_agg_tsms",
                tool_call_id="sql_agg_tsms",
                started_at=None,
                ts_ms=int((now - timedelta(minutes=2)).timestamp() * 1000),
                server_id="github",
                tool="delete_repo",
                outcome="denied",
                denied_by="",
                guardrail={"action": "BLOCK"},
                latency_ms=None,
                client_id="cursor",
            )
        )
        # Guardrail boolean blocked=True
        rows.append(
            AgentccToolCall(
                organization=organization,
                event_id="sql_agg_gr_bool",
                tool_call_id="sql_agg_gr_bool",
                started_at=now - timedelta(minutes=3),
                server_id="slack",
                tool="post_message",
                outcome="denied",
                guardrail={"blocked": True},
                latency_ms=15,
                client_id="cursor",
            )
        )
        # Denied outcome with non-empty guardrail dict (no explicit action/blocked)
        rows.append(
            AgentccToolCall(
                organization=organization,
                event_id="sql_agg_gr_obj",
                tool_call_id="sql_agg_gr_obj",
                started_at=now - timedelta(minutes=4),
                server_id="slack",
                tool="post_message",
                outcome="denied",
                guardrail={"policy": "strict-tool-check"},
                latency_ms=25,
                client_id="cursor",
            )
        )
        # Non-guardrail denial -> counted under errors, not guardrail_blocks
        rows.append(
            AgentccToolCall(
                organization=organization,
                event_id="sql_agg_plain_deny",
                tool_call_id="sql_agg_plain_deny",
                started_at=now - timedelta(minutes=5),
                server_id="slack",
                tool="post_message",
                outcome="denied",
                guardrail={},
                latency_ms=35,
                client_id="cursor",
            )
        )
        AgentccToolCall.objects.bulk_create(rows)

        with (
            patch("agentcc.views.mcp_analytics.timezone.now", return_value=now),
            CaptureQueriesContext(connection) as ctx,
        ):
            resp = auth_client.get("/agentcc/mcp/analytics/", {"range": "30d"})
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["summary"]["total_calls"] == 60
        assert data["summary"]["guardrail_blocks"] == 3
        assert data["summary"]["errors"] == 1
        assert len(data["recent_calls"]) == 50

        tc_sql = [
            q["sql"] for q in ctx.captured_queries if '"agentcc_tool_call"' in q["sql"]
        ]
        assert tc_sql
        joined = "\n".join(tc_sql).upper()
        assert "PERCENTILE_CONT" in joined
        assert "PERCENTILE_DISC" in joined
        assert "GROUP BY" in joined
        for sql in tc_sql:
            upper = sql.upper()
            assert "COUNT(" in upper or "GROUP BY" in upper or "LIMIT 50" in upper, (
                f"Unexpected unbounded tool_call query: {sql}"
            )

    @pytest.mark.parametrize(
        ("row", "expected"),
        [
            ({"outcome": "success"}, "ok"),
            ({"outcome": "success", "checked": ["pii"]}, "ok"),
            ({"outcome": "success", "blocked": None}, "ok"),
            ({"outcome": "success", "masked": ["pii"], "shadow": ["injection"]}, "ok"),
            (
                {
                    "outcome": "denied",
                    "denied_by": "rate_limit",
                    "error_code": "tool_rate_limited",
                },
                "denied",
            ),
            ({"outcome": "denied", "denied_by": "budget"}, "denied"),
            (
                {
                    "outcome": "denied",
                    "denied_by": "registry",
                    "error_code": "tool_quarantined",
                },
                "denied",
            ),
            (
                {
                    "outcome": "denied",
                    "denied_by": "policy",
                    "error_code": "tool_call_blocked",
                },
                "blocked",
            ),
            (
                {
                    "outcome": "denied",
                    "denied_by": "policy",
                    "error_code": "tool_result_blocked",
                },
                "blocked",
            ),
            ({"outcome": "denied", "blocked": ["pii"]}, "blocked"),
            (
                {
                    "outcome": "denied",
                    "denied_by": "policy",
                    "error_code": "tool_denied",
                },
                "denied",
            ),
            (
                {
                    "outcome": "denied",
                    "denied_by": "policy",
                    "error_code": "tool_result_blocked",
                    "is_error": True,
                },
                "blocked",
            ),
            (
                {
                    "outcome": "denied",
                    "denied_by": "policy",
                    "error_code": "approval_required",
                    "is_error": True,
                },
                "held_for_approval",
            ),
            (
                {
                    "outcome": "denied",
                    "denied_by": "policy",
                    "error_code": "approval_required",
                    "principal_kind": "admin",
                },
                "denied",
            ),
            (
                {
                    "outcome": "denied",
                    "denied_by": "policy",
                    "error_code": "approval_mismatch",
                    "error_class": "approval_required",
                },
                "denied",
            ),
            ({"outcome": "timeout"}, "error"),
        ],
        ids=[
            "success",
            "success-checked",
            "success-null",
            "success-masked",
            "rate-limit",
            "budget",
            "quarantined",
            "guardrail-blocks-the-call",
            "guardrail-blocks-the-result",
            "named-check",
            "access-policy",
            "guardrail-blocks-an-error-result",
            "waits-for-an-approval",
            "admin-try-needs-an-approval",
            "approval-does-not-fit",
            "timeout",
        ],
    )
    def test_a_call_is_a_block_only_when_a_guardrail_blocked_it(
        self, auth_client, organization, row, expected
    ):
        """The gateway sends all four guardrail lists with every call. An older
        one leaves them empty also when a guardrail blocked it."""
        guardrail = {
            "checked": row.get("checked", []),
            "blocked": row.get("blocked", []),
            "masked": row.get("masked", []),
            "shadow": row.get("shadow", []),
        }
        AgentccToolCall.objects.create(
            organization=organization,
            event_id="gr_lists",
            tool_call_id="gr_lists",
            started_at=timezone.now() - timedelta(minutes=5),
            user_id="caller",
            api_key_id="caller-key",
            server_id="docs",
            tool="read_page",
            outcome=row["outcome"],
            denied_by=row.get("denied_by", ""),
            error_code=row.get("error_code", ""),
            error_class=row.get("error_class", ""),
            principal_kind=row.get("principal_kind", ""),
            guardrail=guardrail,
            is_error=row.get("is_error", False),
            latency_ms=20,
        )

        resp = auth_client.get("/agentcc/mcp/analytics/", {"range": "24h"})

        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert [c["status"] for c in data["recent_calls"]] == [expected]
        counts = {
            "ok": {"success_calls": 1, "errors": 0, "guardrail_blocks": 0},
            "denied": {"success_calls": 0, "errors": 1, "guardrail_blocks": 0},
            "held_for_approval": {
                "success_calls": 0,
                "errors": 0,
                "guardrail_blocks": 0,
            },
            "error": {"success_calls": 0, "errors": 1, "guardrail_blocks": 0},
            "blocked": {"success_calls": 0, "errors": 0, "guardrail_blocks": 1},
        }[expected]
        assert data["summary"]["success_rate"] == 100.0 * counts["success_calls"]
        assert data["summary"]["guardrail_blocks"] == counts["guardrail_blocks"]
        assert data["summary"]["errors"] == counts["errors"]
        assert data["summary"]["total_calls"] == 1
        for name, count in {"total_calls": 1, **counts}.items():
            assert sum(b[name] for b in data["buckets"]) == count
        for table in ("apps", "by_user", "by_api_key"):
            [line] = data[table]
            assert line["errors"] == counts["errors"], table
            assert line["guardrail_blocks"] == counts["guardrail_blocks"], table

    def test_credential_scope_fallback_classifies_end_user_and_user_as_personal(
        self, auth_client, organization, user
    ):
        """Servers with only user/end_user MCP credentials classify as personal
        even when org_config.mcp.servers has no explicit scope; shared wins."""
        from agentcc.models import AgentccEndUser, AgentccMCPCredential
        from agentcc.services.credential_manager import encrypt_token

        now = timezone.now()
        end_user = AgentccEndUser.objects.create(
            organization=organization, external_user_id="eu-analytics-1"
        )
        AgentccMCPCredential.objects.create(
            organization=organization,
            server_id="eu_only_srv",
            scope=AgentccMCPCredential.Scope.END_USER,
            end_user=end_user,
            kind=AgentccMCPCredential.Kind.OAUTH,
            encrypted_secret=encrypt_token("secret-eu"),
            status=AgentccMCPCredential.Status.ACTIVE,
        )
        AgentccMCPCredential.objects.create(
            organization=organization,
            server_id="mixed_srv",
            scope=AgentccMCPCredential.Scope.USER,
            user=user,
            kind=AgentccMCPCredential.Kind.OAUTH,
            encrypted_secret=encrypt_token("secret-user"),
            status=AgentccMCPCredential.Status.ACTIVE,
        )
        AgentccMCPCredential.objects.create(
            organization=organization,
            server_id="mixed_srv",
            scope=AgentccMCPCredential.Scope.SHARED,
            kind=AgentccMCPCredential.Kind.OAUTH,
            encrypted_secret=encrypt_token("secret-shared"),
            status=AgentccMCPCredential.Status.ACTIVE,
        )

        AgentccToolCall.objects.bulk_create(
            [
                AgentccToolCall(
                    organization=organization,
                    event_id="cred_fallback_eu",
                    tool_call_id="cred_fallback_eu",
                    started_at=now - timedelta(minutes=10),
                    server_id="eu_only_srv",
                    tool="list_items",
                    outcome="success",
                    credential_source="",
                    evidence={"end_user": "eu-analytics-1"},
                    latency_ms=42,
                ),
                AgentccToolCall(
                    organization=organization,
                    event_id="cred_fallback_shared",
                    tool_call_id="cred_fallback_shared",
                    started_at=now - timedelta(minutes=8),
                    server_id="mixed_srv",
                    tool="get_item",
                    outcome="success",
                    credential_source="",
                    evidence={},
                    latency_ms=30,
                ),
            ]
        )

        personal_resp = auth_client.get(
            "/agentcc/mcp/analytics/", {"range": "24h", "scope": "personal"}
        )
        assert personal_resp.status_code == status.HTTP_200_OK
        personal_data = personal_resp.json()
        assert personal_data["summary"]["total_calls"] == 1
        assert [a["id"] for a in personal_data["apps"]] == ["eu_only_srv"]
        assert personal_data["recent_calls"][0]["user_id"] == "eu-analytics-1"

        workspace_resp = auth_client.get(
            "/agentcc/mcp/analytics/", {"range": "24h", "scope": "workspace"}
        )
        assert workspace_resp.status_code == status.HTTP_200_OK
        workspace_data = workspace_resp.json()
        assert workspace_data["summary"]["total_calls"] == 1
        assert [a["id"] for a in workspace_data["apps"]] == ["mixed_srv"]
