"""
End-to-end infrastructure tests for the MCP server.

Tests authentication, sessions, rate limiting, tool groups,
usage recording, connections, and tool listing through the
actual HTTP endpoints.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from mcp_server import rate_limiter
from mcp_server.api_executor import APIExecutionError
from mcp_server.constants import DEFAULT_TOOL_GROUPS
from mcp_server.exceptions import RateLimitExceededError
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.models.usage import MCPUsageRecord

pytestmark = pytest.mark.e2e

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TOOL_CALL_URL = "/mcp/internal/tool-call/"
TOOL_LIST_URL = "/mcp/internal/tools/"
HEALTH_URL = "/mcp/health/"
TOOL_GROUPS_URL = "/mcp/config/tool-groups/"


def _call_tool(client, tool_name, params=None, session_id=None):
    """Convenience wrapper for calling a tool via the internal endpoint."""
    payload = {"tool_name": tool_name, "params": params or {}}
    if session_id:
        payload["session_id"] = session_id
    return client.post(TOOL_CALL_URL, payload, format="json")


# ---------------------------------------------------------------------------
# 1. Authentication E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAuthenticationE2E:
    """Verify that auth is enforced on protected endpoints."""

    def test_unauthenticated_tool_call_returns_403(self):
        client = APIClient()
        response = client.post(
            TOOL_CALL_URL,
            {"tool_name": "whoami", "params": {}},
            format="json",
        )
        assert response.status_code in (401, 403)

    def test_unauthenticated_tool_list_returns_403(self):
        client = APIClient()
        response = client.get(TOOL_LIST_URL)
        assert response.status_code in (401, 403)

    def test_authenticated_tool_call_succeeds(self, auth_client):
        response = _call_tool(auth_client, "whoami")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] is True
        assert "session_id" in data

    def test_health_check_no_auth(self):
        client = APIClient()
        response = client.get(HEALTH_URL)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] is True
        assert data["result"]["healthy"] is True


# ---------------------------------------------------------------------------
# 2. Session Management E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSessionManagementE2E:
    """Verify session creation, reuse, and counter tracking."""

    def test_first_call_creates_session(self, auth_client):
        response = _call_tool(auth_client, "whoami")
        assert response.status_code == 200
        data = response.json()

        session_id = data["session_id"]
        assert session_id is not None

        # Verify session exists in the database
        assert MCPSession.objects.filter(id=session_id).exists()

    def test_session_reuse(self, auth_client):
        """Passing session_id from a previous call should reuse the session."""
        resp1 = _call_tool(auth_client, "whoami")
        session_id = resp1.json()["session_id"]

        resp2 = _call_tool(auth_client, "whoami", session_id=session_id)
        assert resp2.status_code == 200
        assert resp2.json()["session_id"] == session_id

        # Only one session should exist for this connection
        conn = MCPConnection.objects.first()
        assert MCPSession.objects.filter(connection=conn).count() == 1

    def test_session_counter_increments(self, auth_client):
        """tool_call_count should increment with each tool call."""
        resp = _call_tool(auth_client, "whoami")
        session_id = resp.json()["session_id"]

        for _ in range(4):
            _call_tool(auth_client, "whoami", session_id=session_id)

        session = MCPSession.objects.get(id=session_id)
        assert session.tool_call_count == 5

    def test_error_counter_increments(self, auth_client):
        """error_count should increment when a tool call produces an error."""
        resp = _call_tool(auth_client, "whoami")
        session_id = resp.json()["session_id"]

        with patch(
            "mcp_server.views.transport.executor.execute_sync",
            side_effect=APIExecutionError("forced error for testing"),
        ):
            _call_tool(auth_client, "whoami", session_id=session_id)
            _call_tool(auth_client, "whoami", session_id=session_id)

        session = MCPSession.objects.get(id=session_id)
        # 1 success + 2 errors = 3 total calls, 2 errors
        assert session.tool_call_count == 3
        assert session.error_count == 2

    def test_new_session_per_connection(self, auth_client):
        """Calls without session_id should each create a new session."""
        resp1 = _call_tool(auth_client, "whoami")
        resp2 = _call_tool(auth_client, "whoami")

        sid1 = resp1.json()["session_id"]
        sid2 = resp2.json()["session_id"]
        assert sid1 != sid2
        assert MCPSession.objects.count() == 2

    def test_session_last_activity_updates(self, auth_client):
        """last_activity_at should be updated on subsequent calls."""
        resp = _call_tool(auth_client, "whoami")
        session_id = resp.json()["session_id"]

        session = MCPSession.objects.get(id=session_id)
        first_activity = session.last_activity_at

        # Make another call on the same session
        _call_tool(auth_client, "whoami", session_id=session_id)

        session.refresh_from_db()
        # last_activity_at uses auto_now so it updates on every save
        assert session.last_activity_at >= first_activity


# ---------------------------------------------------------------------------
# 3. Usage Recording E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestUsageRecordingE2E:
    """Verify MCPUsageRecord creation and field population."""

    def test_successful_call_records_usage(self, auth_client):
        _call_tool(auth_client, "whoami")

        records = MCPUsageRecord.objects.all()
        assert records.count() == 1
        assert records[0].response_status == "success"

    def test_error_call_records_usage(self, auth_client):
        """A tool call that returns an error result should record status='error'."""
        with patch(
            "mcp_server.views.transport.executor.execute_sync",
            side_effect=APIExecutionError("forced error for testing"),
        ):
            _call_tool(auth_client, "whoami")

        record = MCPUsageRecord.objects.first()
        assert record is not None
        assert record.response_status == "error"

    def test_usage_records_tool_name(self, auth_client):
        _call_tool(auth_client, "whoami")

        record = MCPUsageRecord.objects.first()
        assert record is not None
        assert record.tool_name == "whoami"

    def test_usage_records_latency(self, auth_client):
        _call_tool(auth_client, "whoami")

        record = MCPUsageRecord.objects.first()
        assert record is not None
        assert record.latency_ms >= 0

    def test_multiple_calls_create_multiple_records(self, auth_client):
        resp = _call_tool(auth_client, "whoami")
        session_id = resp.json()["session_id"]

        _call_tool(auth_client, "whoami", session_id=session_id)
        _call_tool(auth_client, "whoami", session_id=session_id)

        assert MCPUsageRecord.objects.count() == 3

    def test_usage_records_request_params(self, auth_client):
        params = {"limit": 5}
        _call_tool(auth_client, "list_datasets", params=params)

        record = MCPUsageRecord.objects.first()
        assert record is not None
        assert record.tool_name == "list_datasets"
        assert record.request_params == params


# ---------------------------------------------------------------------------
# 4. Tool Groups E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestToolGroupsE2E:
    """Verify tool group enable/disable behaviour."""

    def test_all_groups_enabled_by_default(self, auth_client, mcp_connection):
        config = mcp_connection.tool_config
        assert set(config.enabled_groups) == set(DEFAULT_TOOL_GROUPS)

    def test_disabled_tool_preserves_shared_quota(
        self,
        auth_client,
        mcp_connection,
        other_workspace_member,
        seed_call_counts,
        monkeypatch,
    ):
        monkeypatch.setattr(rate_limiter, "_plan_rate_limit_applies", lambda: True)
        config = mcp_connection.tool_config
        config.enabled_groups = [g for g in config.enabled_groups if g != "datasets"]
        config.save()
        minute, day = seed_call_counts(4999)

        response = _call_tool(auth_client, "list_datasets")
        assert response.status_code == 403
        assert "disabled" in response.json()["error"].lower()
        assert cache.get(minute) is None
        assert cache.get(day) == 4999

        member, other = other_workspace_member
        auth_client.force_authenticate(user=member)
        auth_client.set_workspace(other)
        admitted = _call_tool(auth_client, "whoami")
        assert admitted.status_code == 200
        assert admitted.json()["result"]["data"]["id"] == str(member.id)
        assert cache.get(day) == 5000
        limited = _call_tool(auth_client, "whoami")
        assert limited.status_code == 429
        assert "5000 calls/day" in limited.json()["error"]
        assert cache.get(day) == 5000

    def test_enable_group_allows_tool(self, auth_client, user, workspace):
        """With only 'context' enabled, whoami should still work."""
        _call_tool(auth_client, "whoami")

        conn = MCPConnection.objects.get(user=user, workspace=workspace, deleted=False)
        config = conn.tool_config
        config.enabled_groups = ["context"]
        config.save()

        response = _call_tool(auth_client, "whoami")
        assert response.status_code == 200
        assert response.json()["status"] is True

    def test_update_groups_via_api(self, auth_client, user, workspace):
        """PUT /mcp/config/tool-groups/ should persist the group selection."""
        # First ensure connection exists
        _call_tool(auth_client, "whoami")

        subset = ["context", "evaluations"]
        response = auth_client.put(
            TOOL_GROUPS_URL,
            {"enabled_groups": subset},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] is True
        assert set(data["result"]["enabled_groups"]) == set(subset)

        # Verify in DB
        conn = MCPConnection.objects.get(user=user, workspace=workspace, deleted=False)
        config = conn.tool_config
        assert set(config.enabled_groups) == set(subset)

    def test_invalid_group_rejected(self, auth_client):
        """PUT with an invalid group name should return 400."""
        # Ensure connection exists
        _call_tool(auth_client, "whoami")

        response = auth_client.put(
            TOOL_GROUPS_URL,
            {"enabled_groups": ["context", "nonexistent_group"]},
            format="json",
        )
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# 5. Rate Limiting E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRateLimitingE2E:
    """Verify rate limiting enforcement on tool calls."""

    @pytest.mark.requires_ee
    def test_daily_limit_uses_enterprise_plan(
        self, auth_client, subscription_plan, seed_call_counts, user
    ):
        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
            if subscription_plan == "enterprise":
                _, day = seed_call_counts(99_999)
                admitted = _call_tool(auth_client, "whoami")
                assert admitted.status_code == 200
                assert admitted.json()["result"]["data"]["id"] == str(user.id)
                assert cache.get(day) == 100_000

                limited = _call_tool(auth_client, "whoami")
                assert limited.status_code == 429
                assert "100000 calls/day" in limited.json()["error"]
                assert cache.get(day) == 100_000
            else:
                _, day = seed_call_counts(5000)
                response = _call_tool(auth_client, "whoami")
                assert response.status_code == 429
                assert "5000 calls/day" in response.json()["error"]
                assert cache.get(day) == 5000

    def test_rate_limit_allows_normal_usage(self, auth_client):
        """A few calls should all succeed without rate limiting."""
        for _ in range(3):
            response = _call_tool(auth_client, "whoami")
            assert response.status_code == 200

    def test_rate_limit_returns_429(self, auth_client):
        """When rate limit is exceeded, the endpoint should return 429 with Retry-After."""
        with patch(
            "mcp_server.views.transport.check_rate_limit",
            side_effect=RateLimitExceededError(
                "Rate limit exceeded: 20 calls/minute", retry_after=42
            ),
        ):
            response = _call_tool(auth_client, "whoami")

        assert response.status_code == 429
        assert "Retry-After" in response
        assert response["Retry-After"] == "42"
        data = response.json()
        assert data["status"] is False
        assert "rate limit" in data.get("error", "").lower()


# ---------------------------------------------------------------------------
# 6. Connection Management E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestConnectionManagementE2E:
    """Verify MCPConnection auto-creation and reuse."""

    def test_first_call_creates_connection(self, auth_client, user, workspace):
        assert MCPConnection.objects.count() == 0

        _call_tool(auth_client, "whoami")

        assert MCPConnection.objects.count() == 1
        conn = MCPConnection.objects.first()
        assert conn.user == user
        assert conn.workspace == workspace

    def test_connection_reused_across_calls(self, auth_client):
        _call_tool(auth_client, "whoami")
        _call_tool(auth_client, "whoami")

        assert MCPConnection.objects.count() == 1

    def test_connection_has_tool_config(self, auth_client):
        _call_tool(auth_client, "whoami")

        conn = MCPConnection.objects.first()
        assert conn is not None

        # tool_config is a OneToOneField accessed via related name
        config = MCPToolGroupConfig.objects.filter(connection=conn)
        assert config.exists()
        assert set(config.first().enabled_groups) == set(DEFAULT_TOOL_GROUPS)


# ---------------------------------------------------------------------------
# 7. Tool List E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestToolListE2E:
    """Verify the tool listing endpoint."""

    def test_list_all_tools(self, auth_client):
        response = auth_client.get(TOOL_LIST_URL)
        assert response.status_code == 200

        data = response.json()
        assert data["status"] is True

        tools = data["result"]["tools"]
        assert len(tools) > 0

        # Each tool should have these fields
        for tool in tools:
            assert "name" in tool
            assert "description" in tool
            assert "category" in tool

    def test_tool_count_matches_registry(self, auth_client, monkeypatch):
        from mcp_server.generated_registry import registry

        # Entitled to every feature, so each available default-group tool lists.
        monkeypatch.setattr(
            "mcp_server.usage_helpers.check_ee_feature", lambda *_, **__: None
        )
        response = auth_client.get(TOOL_LIST_URL)
        data = response.json()

        returned_count = data["result"]["total"]
        expected = sum(
            1
            for tool in registry.list_all()
            if tool.group in DEFAULT_TOOL_GROUPS
            and tool.is_available()
            and tool.is_switched_on()
        )
        assert returned_count == expected

    def test_disabled_tools_not_in_list(self, auth_client, user, workspace):
        """Disabling a group should remove its tools from the listing."""
        # First call to create connection
        _call_tool(auth_client, "whoami")

        conn = MCPConnection.objects.get(user=user, workspace=workspace, deleted=False)
        config = conn.tool_config
        config.enabled_groups = ["context"]
        config.save()

        response = auth_client.get(TOOL_LIST_URL)
        data = response.json()
        tools = data["result"]["tools"]
        tool_names = {t["name"] for t in tools}

        # 'list_datasets' belongs to 'datasets' group, should NOT be listed
        assert "list_datasets" not in tool_names
        # 'whoami' belongs to 'context' group, should be listed
        assert "whoami" in tool_names
