"""Gateway enforcement visibility tests for denied MCP tool calls."""

from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey, AgentccRequestLog, AgentccToolCall
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.tests.test_mcp_tool_call_ingestion import GOLDEN_KEY_ID, tool_call_entry


@pytest.fixture
def gateway_key(organization):
    return AgentccAPIKey.objects.create(
        gateway_key_id=GOLDEN_KEY_ID,
        name="golden-key",
        organization=organization,
    )


@pytest.fixture
def mcp_tool_call_api_enabled(settings):
    settings.AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED = True
    settings.AGENTCC_MCP_TOOL_CALL_DOWNLOAD_ENABLED = True


def denied_entry(organization, event_id, **changes):
    fields = {
        "event_id": event_id,
        "tool_call_id": event_id,
        "outcome": "denied",
        "is_error": True,
        "error_code": "agent_run_stopped",
        "error_message": "the private refusal detail must not be projected",
        "denied_by": "run_guard",
    }
    fields.update(changes)
    return tool_call_entry(organization, **fields)


@pytest.mark.integration
def test_denied_tool_call_stores_refusal_layer_and_clears_unknown(
    gateway_key, organization
):
    recognized = denied_entry(organization, "tc-denied-layer")
    unknown = denied_entry(
        organization,
        "tc-denied-unknown",
        denied_by="not-an-enforcement-layer",
    )

    ingest_request_logs([recognized, unknown])

    rows = {
        row.event_id: getattr(row, "denied_by", "")
        for row in AgentccToolCall.objects.order_by("event_id")
    }
    assert rows == {
        "tc-denied-layer": "run_guard",
        "tc-denied-unknown": "",
    }


@pytest.mark.integration
def test_denied_tool_call_projects_gateway_log_once(gateway_key, organization):
    denied = denied_entry(
        organization,
        "tc-denied-projection",
        user_id="user-denied",
        latency_ms=417,
    )
    success = tool_call_entry(
        organization,
        event_id="tc-success-no-projection",
        tool_call_id="tc-success-no-projection",
        outcome="success",
        is_error=False,
    )

    with patch("ee.usage.services.emitter.emit") as emit:
        ingest_request_logs([denied, success])
        emit.assert_not_called()

    rows = AgentccRequestLog.no_workspace_objects.filter(
        request_id="mcp_tc-denied-projection"
    )
    assert rows.count() == 1
    projection = rows.get()
    assert projection.organization_id == organization.id
    assert projection.request_id == "mcp_tc-denied-projection"
    assert (
        projection.started_at
        == AgentccToolCall.objects.get(event_id="tc-denied-projection").started_at
    )
    assert projection.latency_ms == 417
    assert (projection.model, projection.provider, projection.status_code) == (
        "",
        "mcp",
        0,
    )
    assert projection.is_error is True
    assert projection.error_code == "agent_run_stopped"
    assert projection.error_source == "gateway"
    assert getattr(projection, "error_category", None) == "denied"
    assert projection.error_message == ""
    assert projection.api_key_id == GOLDEN_KEY_ID
    assert projection.user_id == "user-denied"
    assert projection.agent_run_id == "run_R2"
    assert projection.metadata == {
        "mcp_tool_call_id": "tc-denied-projection",
        "mcp_tool": "fagi.web_search",
        "mcp_server_id": "fagi.web",
        "denied_by": "run_guard",
        "request_kind": "mcp_tool_call",
    }
    assert projection.request_body is None
    assert projection.response_body is None
    assert projection.cost == 0
    assert not AgentccRequestLog.no_workspace_objects.filter(
        request_id="mcp_tc-success-no-projection"
    ).exists()

    ingest_request_logs([denied])
    assert rows.count() == 1


@pytest.mark.integration
@pytest.mark.api
def test_denied_log_filter_returns_only_the_denied_projection(
    auth_client, gateway_key, organization, workspace
):
    denied = denied_entry(organization, "tc-denied-filter")
    success = tool_call_entry(
        organization,
        event_id="tc-success-filter",
        tool_call_id="tc-success-filter",
        outcome="success",
        is_error=False,
    )
    ingest_request_logs([denied, success])
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-ordinary-429",
        status_code=429,
        is_error=True,
        error_code="rate_limit_exceeded",
        error_source="gateway",
    )
    unfiltered = auth_client.get("/agentcc/request-logs/")
    assert unfiltered.status_code == 200, unfiltered.content
    assert "req-ordinary-429" in {
        row["request_id"] for row in unfiltered.json()["results"]
    }

    response = auth_client.get("/agentcc/request-logs/", {"error_category": "denied"})

    assert response.status_code == 200, response.content
    results = response.json()["results"]
    assert len(results) == 1
    assert results[0]["request_id"] == "mcp_tc-denied-filter"
    assert results[0].get("error_category") == "denied"


@pytest.mark.integration
@pytest.mark.api
def test_tool_call_apis_expose_refusal_layer(
    auth_client, gateway_key, organization, mcp_tool_call_api_enabled
):
    ingest_request_logs([denied_entry(organization, "tc-denied-api")])
    row = AgentccToolCall.objects.get(event_id="tc-denied-api")

    listed = auth_client.get("/agentcc/mcp/tool-calls/")
    assert listed.status_code == 200, listed.content
    listed_rows = listed.json()["results"]
    listed_row = next(item for item in listed_rows if item["event_id"] == row.event_id)
    assert listed_row.get("denied_by") == "run_guard"

    detail = auth_client.get(f"/agentcc/mcp/tool-calls/{row.pk}/")
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"].get("denied_by") == "run_guard"
