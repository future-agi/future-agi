"""Tests for MCP Call log scope filtering parity with MCP Analytics."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccToolCall
from agentcc.views.mcp_analytics import MCPAnalyticsView
from agentcc.views.mcp_tool_calls import MCPToolCallExportView, MCPToolCallListView
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


def _seed_org_admin():
    org = Organization.objects.create(name="Scope Org")
    user = User.objects.create_user(
        email="scope-admin@example.com",
        password="test-password-123",
        organization=org,
    )
    OrganizationMembership.objects.create(
        organization=org, user=user, level=Level.ADMIN
    )
    return org, user


def test_call_log_scope_matches_analytics_and_rejects_unknown(settings):
    settings.AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED = True
    org, admin = _seed_org_admin()
    recent = timezone.now() - timedelta(minutes=5)

    personal = AgentccToolCall.objects.create(
        organization=org,
        event_id="evt-scope-personal",
        tool_call_id="tc-scope-personal",
        server_id="srv-p",
        tool="gmail.read",
        outcome="success",
        credential_source="personal",
        started_at=recent,
    )
    workspace = AgentccToolCall.objects.create(
        organization=org,
        event_id="evt-scope-workspace",
        tool_call_id="tc-scope-workspace",
        server_id="srv-w",
        tool="slack.post",
        outcome="success",
        credential_source="workspace",
        started_at=recent,
    )

    factory = APIRequestFactory()
    list_view = MCPToolCallListView.as_view()
    export_view = MCPToolCallExportView.as_view()
    analytics_view = MCPAnalyticsView.as_view()

    for scope, expected_pk in (("personal", personal.pk), ("workspace", workspace.pk)):
        list_req = factory.get("/agentcc/mcp/tool-calls/", {"scope": scope})
        force_authenticate(list_req, user=admin)
        list_resp = list_view(list_req)
        assert list_resp.status_code == 200
        assert [row["id"] for row in list_resp.data["results"]] == [expected_pk]

        exp_req = factory.get(
            "/agentcc/mcp/tool-calls/export/", {"scope": scope, "format": "json"}
        )
        force_authenticate(exp_req, user=admin)
        exp_resp = export_view(exp_req)
        assert exp_resp.status_code == 200

        an_req = factory.get("/agentcc/mcp/analytics/", {"scope": scope})
        force_authenticate(an_req, user=admin)
        an_resp = analytics_view(an_req)
        assert an_resp.status_code == 200
        assert an_resp.data["summary"]["total_calls"] == len(list_resp.data["results"])

    bad_req = factory.get("/agentcc/mcp/tool-calls/", {"scope": "bogus"})
    force_authenticate(bad_req, user=admin)
    bad_resp = list_view(bad_req)
    assert bad_resp.status_code == 400
    assert "scope must be all, personal, or workspace" in str(bad_resp.data)


def test_call_log_user_id_filter_matches_end_user_when_user_id_empty(settings):
    settings.AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED = True
    org, admin = _seed_org_admin()
    recent = timezone.now() - timedelta(minutes=5)

    end_user_call = AgentccToolCall.objects.create(
        organization=org,
        event_id="evt-end-user-only",
        tool_call_id="tc-end-user-only",
        server_id="srv-p",
        tool="gmail.read",
        outcome="success",
        user_id="",
        evidence={"end_user": "alice@example.test"},
        started_at=recent,
    )
    # Row with explicit user_id must not be matched by its evidence.end_user alone
    # when user_id points to someone else.
    AgentccToolCall.objects.create(
        organization=org,
        event_id="evt-other-user",
        tool_call_id="tc-other-user",
        server_id="srv-p",
        tool="gmail.read",
        outcome="success",
        user_id="bob-id",
        evidence={"end_user": "alice@example.test"},
        started_at=recent,
    )

    factory = APIRequestFactory()
    list_view = MCPToolCallListView.as_view()
    analytics_view = MCPAnalyticsView.as_view()

    an_req = factory.get("/agentcc/mcp/analytics/")
    force_authenticate(an_req, user=admin)
    an_resp = analytics_view(an_req)
    assert an_resp.status_code == 200
    by_user = {row["user_id"]: row["calls"] for row in an_resp.data["by_user"]}
    assert by_user.get("alice@example.test") == 1

    list_req = factory.get(
        "/agentcc/mcp/tool-calls/", {"user_id": "alice@example.test"}
    )
    force_authenticate(list_req, user=admin)
    list_resp = list_view(list_req)
    assert list_resp.status_code == 200
    assert [row["id"] for row in list_resp.data["results"]] == [end_user_call.pk]
