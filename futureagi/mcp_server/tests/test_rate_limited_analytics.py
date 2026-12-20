"""Regression tests for recording and reporting rate-limited MCP tool calls."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from mcp_server.api_executor import MCPRequestContext
from mcp_server.exceptions import RateLimitExceededError
from mcp_server.mcp_app import call_generated_tool
from mcp_server.models.session import MCPSession
from mcp_server.models.usage import MCPUsageRecord


def test_stdio_rate_limited_call_recorded_and_reported_separately(
    auth_client, user, organization, workspace, django_capture_on_commit_callbacks
):
    """Admitting one stdio call and throttling the next records one execution
    and one rate-limited attempt without charging quota or distorting metrics."""
    rate_limit_effects = [None, RateLimitExceededError(retry_after=60)]
    mock_emit = MagicMock()

    # Calls to the platform's own MCP server are not billed (the BYO MCP meter
    # covers customer-owned servers only), so neither call emits a usage event.
    # The commit callbacks run while emit is still patched (the innermost
    # context exits first), so a usage event emitted on commit would be counted.
    with (
        patch(
            "mcp_server.views.transport.check_rate_limit",
            side_effect=rate_limit_effects,
        ),
        patch(
            "mcp_server.views.transport.executor.execute_sync",
            return_value={"user": user.email},
        ) as mock_exec,
        patch("ee.usage.services.emitter.emit", mock_emit),
        django_capture_on_commit_callbacks(execute=True),
    ):
        resp1 = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )
        assert resp1.status_code == 200
        session_id = resp1.data["session_id"]

        resp2 = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}, "session_id": session_id},
            format="json",
        )
        assert resp2.status_code == 429
        assert resp2["Retry-After"] == "60"

    assert mock_exec.call_count == 1
    assert mock_emit.call_count == 0

    session = MCPSession.objects.get(id=session_id)
    assert session.tool_call_count == 1
    assert session.error_count == 0

    records = MCPUsageRecord.objects.filter(
        organization=organization, tool_name="whoami"
    )
    assert records.filter(response_status="success").count() == 1
    assert records.filter(response_status="rate_limited").count() == 1
    records.filter(response_status="success").update(latency_ms=120)

    summary = auth_client.get("/mcp/analytics/summary/")
    assert summary.status_code == 200
    s = summary.data["result"]
    assert s["total_calls"] == 1
    assert s["error_count"] == 0
    assert s["error_rate"] == 0.0
    assert s["rate_limited_count"] == 1
    assert s["avg_latency_ms"] == 120.0
    assert s["p50_latency_ms"] == 120.0
    assert s["p95_latency_ms"] == 120.0

    tools = auth_client.get("/mcp/analytics/tools/")
    assert tools.status_code == 200
    whoami_row = next(r for r in tools.data["result"] if r["tool_name"] == "whoami")
    assert whoami_row["call_count"] == 1
    assert whoami_row["error_rate"] == 0.0
    assert whoami_row["avg_latency_ms"] == 120.0
    assert whoami_row["rate_limited_count"] == 1

    timeline = auth_client.get("/mcp/analytics/timeline/")
    assert timeline.status_code == 200
    assert len(timeline.data["result"]) == 1
    bucket = timeline.data["result"][0]
    assert bucket["call_count"] == 1
    assert bucket["error_count"] == 0
    assert bucket["rate_limited_count"] == 1
    assert bucket["avg_latency_ms"] == 120.0


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_streamable_http_rate_limited_call_recorded_and_reported(
    auth_client, user, organization, workspace
):
    """Streamable HTTP records quota refusals once as rate_limited without
    running the tool or counting them as executed calls in analytics."""
    from asgiref.sync import sync_to_async

    context = MCPRequestContext(
        user=user,
        organization=organization,
        workspace=workspace,
    )
    rate_limit_effects = [None, RateLimitExceededError(retry_after=45)]
    mock_emit = MagicMock()

    with (
        patch("mcp_server.mcp_app._current_context", return_value=context),
        patch(
            "mcp_server.rate_limiter.check_rate_limit",
            side_effect=rate_limit_effects,
        ),
        patch(
            "mcp_server.mcp_app.executor.execute",
            new=AsyncMock(return_value={"user": user.email}),
        ) as mock_exec,
        patch("ee.usage.services.emitter.emit", mock_emit),
    ):
        res1 = await call_generated_tool("whoami", {})
        res2 = await call_generated_tool("whoami", {})

    assert res1.isError is False
    assert res2.isError is True
    assert res2.structuredContent["error"]["code"] == "RATE_LIMITED"
    assert mock_exec.await_count == 1
    # A platform MCP call is recorded for audit, never billed.
    assert mock_emit.call_count == 0

    def _assert_records_and_analytics():
        records = MCPUsageRecord.objects.filter(
            organization=organization, tool_name="whoami"
        )
        assert records.filter(response_status="success").count() == 1
        assert records.filter(response_status="rate_limited").count() == 1
        records.filter(response_status="success").update(latency_ms=80)

        summary = auth_client.get("/mcp/analytics/summary/")
        assert summary.status_code == 200
        assert summary.data["result"]["total_calls"] == 1
        assert summary.data["result"]["error_rate"] == 0.0
        assert summary.data["result"]["rate_limited_count"] == 1
        assert summary.data["result"]["avg_latency_ms"] == 80.0

        tools = auth_client.get("/mcp/analytics/tools/")
        assert tools.status_code == 200
        whoami_row = next(r for r in tools.data["result"] if r["tool_name"] == "whoami")
        assert whoami_row["call_count"] == 1
        assert whoami_row["rate_limited_count"] == 1
        assert whoami_row["avg_latency_ms"] == 80.0

        timeline = auth_client.get("/mcp/analytics/timeline/")
        assert timeline.status_code == 200
        assert timeline.data["result"][0]["call_count"] == 1
        assert timeline.data["result"][0]["rate_limited_count"] == 1

    await sync_to_async(_assert_records_and_analytics)()


def test_stdio_rate_limited_call_without_session_does_not_allocate_session(
    auth_client, organization
):
    """A rate-limited stdio call without an existing session allocates no row."""
    with (
        patch(
            "mcp_server.views.transport.check_rate_limit",
            side_effect=RateLimitExceededError(retry_after=60),
        ),
        patch("mcp_server.views.transport.executor.execute_sync") as mock_exec,
    ):
        resp = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )

    assert resp.status_code == 429
    assert resp["Retry-After"] == "60"
    assert mock_exec.call_count == 0
    assert MCPSession.objects.filter(organization=organization).count() == 0
    assert MCPUsageRecord.objects.filter(organization=organization).count() == 0


def test_stdio_rate_limited_call_with_unknown_session_does_not_allocate_session(
    auth_client, organization
):
    """A rate-limited stdio call naming an unknown session allocates no row."""
    with (
        patch(
            "mcp_server.views.transport.check_rate_limit",
            side_effect=RateLimitExceededError(retry_after=60),
        ),
        patch("mcp_server.views.transport.executor.execute_sync") as mock_exec,
    ):
        resp = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}, "session_id": str(uuid4())},
            format="json",
        )

    assert resp.status_code == 429
    assert resp["Retry-After"] == "60"
    assert mock_exec.call_count == 0
    assert MCPSession.objects.filter(organization=organization).count() == 0
    assert MCPUsageRecord.objects.filter(organization=organization).count() == 0
