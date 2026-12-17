import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from mcp_server.models.session import MCPSession
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.session_manager import STALE_SESSION_HOURS
from mcp_server.usage_helpers import FILTERED_NAMES_KEY, get_or_create_session

AUTH_REQUIRED_STATUS_CODES = (401, 403)


class TestMCPHealthView:
    def test_health_unauthenticated(self, db):
        client = APIClient()
        response = client.get("/mcp/health/")
        assert response.status_code == 200
        assert response.data["status"] is True
        assert response.data["result"]["healthy"] is True


class TestMCPToolCallView:
    def test_tool_call_whoami(self, auth_client, user, workspace):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )
        assert response.status_code == 200
        assert response.data["status"] is True
        assert user.email in response.data["result"]["content"]

    def test_tool_call_missing_name(self, auth_client):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"params": {}},
            format="json",
        )
        assert response.status_code == 400

    def test_tool_call_nonexistent_tool(self, auth_client):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "nonexistent_tool", "params": {}},
            format="json",
        )
        assert response.status_code == 404

    def test_tool_call_creates_session(self, auth_client, user, workspace):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )
        assert response.status_code == 200
        assert "session_id" in response.data

        session_id = response.data["session_id"]
        session = MCPSession.objects.get(id=session_id)
        assert session.tool_call_count == 1

    def test_tool_call_reuses_session(self, auth_client, user, workspace):
        # First call
        resp1 = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )
        session_id = resp1.data["session_id"]

        # Second call with same session
        resp2 = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}, "session_id": session_id},
            format="json",
        )
        assert resp2.data["session_id"] == session_id

        session = MCPSession.objects.get(id=session_id)
        assert session.tool_call_count == 2

    def test_tool_call_records_usage(self, auth_client, user, workspace):
        auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )

        records = MCPUsageRecord.objects.filter(tool_name="whoami")
        assert records.count() == 1
        assert records.first().response_status == "success"

    def test_tool_call_keeps_a_search_phrase_out_of_usage_records(
        self, auth_client, user, workspace
    ):
        phrase = "synthetic-stdio-search-phrase"
        auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "list_skills",
                "params": {"content_search": phrase, "page_size": 5},
            },
            format="json",
        )

        (record,) = MCPUsageRecord.objects.filter(tool_name="list_skills")
        assert record.request_params == {
            "content_search": "[Filtered]",
            "page_size": 5,
        }
        assert phrase not in record.error_message

    def test_tool_call_list_datasets(self, auth_client):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "list_datasets", "params": {}},
            format="json",
        )
        assert response.status_code == 200
        assert response.data["status"] is True
        assert response.data["result"]["data"] == {
            "datasets": [],
            "total_pages": 0,
            "total_count": 0,
        }

    def test_disabled_tool_preserves_quota(
        self, auth_client, mcp_connection, seed_call_counts
    ):
        config = mcp_connection.tool_config
        config.enabled_groups.remove("datasets")
        config.save(update_fields=["enabled_groups"])
        minute_key, day_key = seed_call_counts(4999)

        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "list_datasets", "params": {}},
            format="json",
        )

        assert response.status_code == 403
        assert "disabled" in response.json()["error"].lower()
        assert cache.get(day_key) == 4999
        assert cache.get(minute_key) is None

    def test_deactivated_connection_blocks_discovery_and_dispatch_until_reactivated(
        self, auth_client, mcp_connection, seed_call_counts
    ):
        active_call = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "list_datasets", "params": {}},
            format="json",
        )
        assert active_call.status_code == 200
        sessions_before = MCPSession.objects.filter(connection=mcp_connection).count()

        deactivate = auth_client.put(
            "/mcp/config/",
            {"is_active": False},
            format="json",
        )
        assert deactivate.status_code == 200
        assert deactivate.data["result"]["is_active"] is False

        inactive_tools = auth_client.get("/mcp/internal/tools/")
        assert inactive_tools.status_code == 200
        assert inactive_tools.data["result"]["tools"] == []
        assert inactive_tools.data["result"]["total"] == 0

        minute_key, day_key = seed_call_counts(4999)
        with patch("mcp_server.views.transport.executor.execute_sync") as execute_mock:
            inactive_call = auth_client.post(
                "/mcp/internal/tool-call/",
                {"tool_name": "list_datasets", "params": {}},
                format="json",
            )

        assert inactive_call.status_code == 403
        assert "disabled" in inactive_call.json()["error"].lower()
        execute_mock.assert_not_called()
        assert cache.get(day_key) == 4999
        assert cache.get(minute_key) is None
        assert (
            MCPSession.objects.filter(connection=mcp_connection).count()
            == sessions_before
        )

        reactivate = auth_client.put(
            "/mcp/config/",
            {"is_active": True},
            format="json",
        )
        assert reactivate.status_code == 200
        assert reactivate.data["result"]["is_active"] is True

        restored_tools = auth_client.get("/mcp/internal/tools/")
        assert restored_tools.status_code == 200
        restored_names = {t["name"] for t in restored_tools.data["result"]["tools"]}
        assert "list_datasets" in restored_names

        restored_call = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "list_datasets", "params": {}},
            format="json",
        )
        assert restored_call.status_code == 200
        assert restored_call.data["status"] is True

    def test_tool_call_unauthenticated(self, db):
        client = APIClient()
        response = client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES


DATABASE_URL = "postgres://u:p@h/db"
PROVIDER_KEY = "vapi-private-key-value"
VAPI_PUBLIC_KEY = "vapi-public-key-value"


class TestMCPToolCallRedaction:
    def _call(self, auth_client, tool_name, params):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": tool_name, "params": params},
            format="json",
        )
        record = MCPUsageRecord.objects.get(tool_name=tool_name)
        return response, record

    def _assert_no_values(self, response, record):
        stored = json.dumps(record.request_params) + record.error_message
        for value in (DATABASE_URL, PROVIDER_KEY, '"x"'):
            assert value not in stored
        assert DATABASE_URL not in json.dumps(response.data)

    def test_connect_agent_env_values(self, auth_client):
        response, record = self._call(
            auth_client,
            "connect_agent",
            {
                "kind": "archive",
                "archive_artifact_id": str(uuid.uuid4()),
                "name": "Support",
                "env_values": {"DATABASE_URL": DATABASE_URL, "MODE": "x"},
            },
        )
        assert record.request_params["env_values"] == {
            "DATABASE_URL": "[Filtered]",
            "MODE": "[Filtered]",
        }
        assert record.request_params["name"] == "Support"
        self._assert_no_values(response, record)

    def test_invalid_env_values_are_not_echoed(self, auth_client):
        response, record = self._call(
            auth_client,
            "connect_agent",
            {"kind": "archive", "name": "Support", "env_values": DATABASE_URL},
        )
        assert response.status_code == 400
        assert "env_values failed the type check" in response.data["message"]
        assert record.request_params["env_values"] == "[Filtered]"
        self._assert_no_values(response, record)

    def test_change_agent_version_secret_values(self, auth_client):
        response, record = self._call(
            auth_client,
            "change_agent_version",
            {
                "agent_id": str(uuid.uuid4()),
                "kind": "credentials",
                "secret_values": {"DATABASE_URL": DATABASE_URL},
            },
        )
        assert record.request_params["secret_values"] == {"DATABASE_URL": "[Filtered]"}
        self._assert_no_values(response, record)

    @pytest.mark.parametrize(
        "tool_name", ["preflight_environment_build", "create_environment_build"]
    )
    def test_build_credential_values_and_nested_env(self, auth_client, tool_name):
        response, record = self._call(
            auth_client,
            tool_name,
            {
                "credential_values": {"VAPI_API_KEY": PROVIDER_KEY},
                "agent": {
                    "connector": "vapi",
                    "config": {
                        "env": {"DATABASE_URL": DATABASE_URL},
                        "steps": [{"tool_values": {"MODE": "x"}}],
                    },
                },
            },
        )
        params = record.request_params
        assert params["credential_values"] == {"VAPI_API_KEY": "[Filtered]"}
        config = params["agent"]["config"]
        assert config["env"] == {"DATABASE_URL": "[Filtered]"}
        assert config["steps"][0]["tool_values"] == {"MODE": "[Filtered]"}
        assert params["agent"]["connector"] == "vapi"
        self._assert_no_values(response, record)

    def test_create_agent_vapi_public_key_redacted(self, auth_client):
        response, record = self._call(
            auth_client,
            "create_agent",
            {
                "agent_name": "Vapi redacted agent",
                "agent_type": "voice",
                "provider": "vapi",
                "assistant_id": "made-up-assistant",
                "commit_message": "Initial",
                "languages": ["en"],
                "vapi_public_key": VAPI_PUBLIC_KEY,
            },
        )
        assert response.status_code == 200, response.data
        assert record.request_params["agent_name"] == "Vapi redacted agent"
        assert record.request_params["vapi_public_key"] == "[Filtered]"
        stored = json.dumps(record.request_params) + record.error_message
        assert VAPI_PUBLIC_KEY not in stored
        assert VAPI_PUBLIC_KEY not in json.dumps(response.data, default=str)


class TestMCPToolCallSkillText:
    marker = "PRIVATE-SKILL-TEXT-MARKER"

    def _call(self, auth_client, params):
        auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "publish_skill", "params": params},
            format="json",
        )
        return MCPUsageRecord.objects.get(tool_name="publish_skill").request_params

    def test_unknown_key_with_file_text_is_not_stored(self, auth_client):
        stored = self._call(
            auth_client,
            {
                "files": [{"path": "SKILL.md", "content": self.marker}],
                "dry_run": True,
                "documents": [{"path": "SKILL.md", "content": self.marker}],
            },
        )
        assert "documents" not in stored
        assert stored[FILTERED_NAMES_KEY] == 1
        assert stored["dry_run"] is True
        assert "content" not in stored["files"][0]
        assert self.marker not in json.dumps(stored)

    def test_unknown_key_without_files_is_redacted(self, auth_client):
        stored = self._call(
            auth_client, {"bundle": {"SKILL.md": self.marker}, "note": "n"}
        )
        assert stored == {FILTERED_NAMES_KEY: 1, "note": "n"}


class TestMCPToolListView:
    def test_list_tools(self, auth_client):
        response = auth_client.get("/mcp/internal/tools/")
        assert response.status_code == 200
        assert response.data["status"] is True
        assert response.data["result"]["total"] > 0

        tool_names = [t["name"] for t in response.data["result"]["tools"]]
        assert "whoami" in tool_names

    def test_list_tools_unauthenticated(self, db):
        client = APIClient()
        response = client.get("/mcp/internal/tools/")
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES


class TestMCPConfigView:
    def test_get_config_creates_default(self, auth_client, user, workspace):
        response = auth_client.get("/mcp/config/")
        assert response.status_code == 200
        assert response.data["status"] is True
        assert "tool_config" in response.data["result"]

    def test_update_config(self, auth_client, user, workspace):
        # Get first to create default
        auth_client.get("/mcp/config/")

        response = auth_client.put(
            "/mcp/config/",
            {"connection_mode": "stdio", "is_active": True},
            format="json",
        )
        assert response.status_code == 200
        assert response.data["result"]["connection_mode"] == "stdio"

    def test_self_hosted_mcp_url_is_the_api_public_url(
        self, auth_client, user, workspace, settings
    ):
        """BASE_URL keeps its in-container default while ./bin/install can
        move the published port; the hint names the URL users reach."""
        settings.CLOUD_DEPLOYMENT = ""
        settings.BASE_URL = "http://localhost:8000"
        settings.FI_API_PUBLIC_URL = "http://localhost:8010/"

        response = auth_client.get("/mcp/config/")

        assert response.status_code == 200
        assert response.data["result"]["mcp_url"] == "http://localhost:8010/mcp"

    def test_cloud_mcp_url_is_base_url(self, auth_client, user, workspace, settings):
        settings.CLOUD_DEPLOYMENT = "US"
        settings.BASE_URL = "https://api.futureagi.com"
        settings.FI_API_PUBLIC_URL = "http://localhost:8010"

        response = auth_client.get("/mcp/config/")

        assert response.status_code == 200
        assert response.data["result"]["mcp_url"] == "https://api.futureagi.com/mcp"

    def test_mcp_server_host_overrides_the_api_url(
        self, auth_client, user, workspace, settings
    ):
        settings.CLOUD_DEPLOYMENT = ""
        settings.FI_API_PUBLIC_URL = "http://localhost:8010"
        settings.MCP_SERVER_HOST = "https://mcp.acme.test"

        response = auth_client.get("/mcp/config/")

        assert response.status_code == 200
        assert response.data["result"]["mcp_url"] == "https://mcp.acme.test/mcp"


class TestMCPToolGroupsView:
    def test_get_default_groups(self, auth_client):
        response = auth_client.get("/mcp/config/tool-groups/")
        assert response.status_code == 200
        result = response.data["result"]
        assert "context" in result["enabled_groups"]
        assert "users" not in result["enabled_groups"]
        slugs = {group["slug"] for group in result["available_groups"]}
        assert "gateway" in slugs
        assert "users" not in slugs
        assert "docs" not in slugs

    def test_update_groups(self, auth_client, user, workspace):
        response = auth_client.put(
            "/mcp/config/tool-groups/",
            {"enabled_groups": ["context", "datasets"]},
            format="json",
        )
        assert response.status_code == 200
        assert set(response.data["result"]["enabled_groups"]) == {"context", "datasets"}

    def test_invalid_group(self, auth_client):
        response = auth_client.put(
            "/mcp/config/tool-groups/",
            {"enabled_groups": ["invalid_group"]},
            format="json",
        )
        assert response.status_code == 400


class TestMCPSessionListView:
    def test_list_sessions_empty(self, auth_client):
        response = auth_client.get("/mcp/sessions/")
        assert response.status_code == 200
        assert response.data["status"] is True

    def test_list_sessions_with_data(self, auth_client, mcp_session):
        response = auth_client.get("/mcp/sessions/")
        assert response.status_code == 200
        assert len(response.data["result"]) >= 1

    def test_list_sessions_status_filter(self, auth_client, mcp_session):
        response = auth_client.get("/mcp/sessions/?status=active")
        assert response.status_code == 200
        assert response.data["status"] is True
        assert len(response.data["result"]) >= 1
        assert all(row["status"] == "active" for row in response.data["result"])

    @pytest.mark.parametrize(
        ("seconds_past_cutoff", "expected_count"), [(0, 1), (1, 0)]
    )
    def test_active_session_cutoff(
        self, auth_client, mcp_session, seconds_past_cutoff, expected_count
    ):
        now = mcp_session.last_activity_at + timedelta(
            hours=STALE_SESSION_HOURS, seconds=seconds_past_cutoff
        )
        with patch("django.utils.timezone.now", return_value=now):
            listed = auth_client.get("/mcp/sessions/?status=active")
            summary = auth_client.get("/mcp/analytics/summary/")

        assert listed.status_code == summary.status_code == 200
        assert [row["id"] for row in listed.data["result"]] == (
            [str(mcp_session.pk)] if expected_count else []
        )
        assert summary.data["result"]["active_sessions"] == expected_count

    def test_revoke_session(self, auth_client, mcp_session):
        response = auth_client.delete(f"/mcp/sessions/{mcp_session.id}/")
        assert response.status_code == 200

        mcp_session.refresh_from_db()
        assert mcp_session.status == "revoked"


class TestMCPAnalyticsViews:
    def test_analytics_summary(self, auth_client):
        response = auth_client.get("/mcp/analytics/summary/")
        assert response.status_code == 200
        assert "total_calls" in response.data["result"]

    def test_stale_http_session_is_hidden_then_closed_on_return(
        self, auth_client, mcp_connection
    ):
        old = get_or_create_session(mcp_connection, transport="streamable_http")
        after_cutoff = old.last_activity_at + timedelta(
            hours=STALE_SESSION_HOURS, seconds=1
        )
        with patch("django.utils.timezone.now", return_value=after_cutoff):
            summary = auth_client.get("/mcp/analytics/summary/")
            listed = auth_client.get("/mcp/sessions/", {"status": "active"})
            assert summary.status_code == 200
            assert summary.data["result"]["total_sessions"] == 1
            assert summary.data["result"]["active_sessions"] == 0
            assert listed.status_code == 200
            assert listed.data["result"] == []

            replacement = get_or_create_session(
                mcp_connection, transport="streamable_http"
            )
            summary = auth_client.get("/mcp/analytics/summary/")
            listed = auth_client.get("/mcp/sessions/", {"status": "active"})

        old.refresh_from_db()
        assert (old.status, old.ended_at) == ("disconnected", after_cutoff)
        assert summary.status_code == 200
        assert summary.data["result"]["total_sessions"] == 2
        assert summary.data["result"]["active_sessions"] == 1
        assert listed.status_code == 200
        assert [row["id"] for row in listed.data["result"]] == [str(replacement.pk)]

    def test_analytics_tools(self, auth_client):
        response = auth_client.get("/mcp/analytics/tools/")
        assert response.status_code == 200

    def test_analytics_timeline(self, auth_client):
        response = auth_client.get("/mcp/analytics/timeline/")
        assert response.status_code == 200
