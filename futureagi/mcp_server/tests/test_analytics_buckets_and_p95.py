"""Tests for MCP analytics SQL buckets and p50/p95 latency."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from mcp_server.models.usage import MCPUsageRecord
from mcp_server.serializers.usage import (
    MCPUsageSummarySerializer,
    MCPUsageTimelineSerializer,
)
from mcp_server.views.analytics import (
    MCPAnalyticsSummaryView,
    MCPAnalyticsTimelineView,
)


@pytest.fixture
def record_calls(mcp_session):
    def record(latencies, response_status="success"):
        MCPUsageRecord.objects.bulk_create(
            MCPUsageRecord(
                session=mcp_session,
                organization=mcp_session.organization,
                workspace=mcp_session.workspace,
                user=mcp_session.user,
                tool_name="whoami",
                tool_group="context",
                response_status=response_status,
                latency_ms=latency,
            )
            for latency in latencies
        )

    return record


def _summary_percentiles(client):
    response = client.get("/mcp/analytics/summary/")
    assert response.status_code == 200
    result = response.data["result"]
    return result["p50_latency_ms"], result["p95_latency_ms"]


def test_summary_percentiles_count_every_call(auth_client, record_calls):
    """A cap on the calls read, fastest first, would lower both values."""
    record_calls(range(12_001))

    assert _summary_percentiles(auth_client) == (6000.0, 11400.0)


@pytest.mark.parametrize(
    ("latencies", "expected"),
    [
        ([], (0.0, 0.0)),
        ([42], (42.0, 42.0)),
        ([100, 50, 400, 200, 150], (150.0, 360.0)),
    ],
    ids=["no-calls", "one-call", "between-two-calls"],
)
def test_summary_percentiles_interpolate_and_skip_rate_limited_calls(
    auth_client, record_calls, latencies, expected
):
    record_calls(latencies)
    record_calls([9_000] * 10, response_status="rate_limited")

    assert _summary_percentiles(auth_client) == expected


def test_mcp_analytics_summary_returns_p50_p95_error_count_and_buckets():
    bucket_ts = datetime(2026, 12, 11, 9, 0, 0, tzinfo=UTC)
    usage_qs = MagicMock()
    usage_qs.aggregate.return_value = {
        "total_calls": 40,
        "avg_latency_ms": 125.44,
        "p50_latency_ms": 150.0,
        "p95_latency_ms": 360.04,
        "error_count": 4,
        "rate_limited_count": 0,
    }
    usage_qs.annotate.return_value.values.return_value.annotate.return_value.order_by.return_value = [
        {
            "bucket": bucket_ts,
            "call_count": 40,
            "error_count": 4,
            "rate_limited_count": 0,
            "avg_latency_ms": 125.44,
        }
    ]

    session_qs = MagicMock()
    session_qs.count.return_value = 3

    request = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        user=SimpleNamespace(organization=None),
        query_params={"days": "7"},
    )
    with (
        patch(
            "mcp_server.views.analytics.MCPUsageRecord.objects.filter",
            return_value=usage_qs,
        ),
        patch(
            "mcp_server.views.analytics.MCPSession.objects.filter",
            return_value=session_qs,
        ),
    ):
        response = MCPAnalyticsSummaryView().get(request)

    assert response.status_code == 200
    result = response.data["result"]
    assert result["total_calls"] == 40
    assert result["error_count"] == 4
    assert result["error_rate"] == 10.0
    assert result["avg_latency_ms"] == 125.4
    assert result["p50_latency_ms"] == 150.0
    assert result["p95_latency_ms"] == 360.0
    assert len(result["buckets"]) == 1
    assert result["buckets"][0] == {
        "timestamp": bucket_ts,
        "call_count": 40,
        "error_count": 4,
        "rate_limited_count": 0,
        "avg_latency_ms": 125.4,
    }

    # Contract serializer validates the exact payload shape
    ser = MCPUsageSummarySerializer(data=result)
    assert ser.is_valid(), ser.errors


def test_mcp_analytics_timeline_returns_enriched_sql_buckets():
    bucket_ts = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    usage_qs = MagicMock()
    usage_qs.annotate.return_value.values.return_value.annotate.return_value.order_by.return_value = [
        {
            "bucket": bucket_ts,
            "call_count": 12,
            "error_count": 2,
            "avg_latency_ms": 88.66,
        }
    ]
    request = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        user=SimpleNamespace(organization=None),
        query_params={"days": "1"},
    )
    with patch(
        "mcp_server.views.analytics.MCPUsageRecord.objects.filter",
        return_value=usage_qs,
    ):
        response = MCPAnalyticsTimelineView().get(request)

    assert response.status_code == 200
    rows = response.data["result"]
    assert rows == [
        {
            "timestamp": bucket_ts,
            "call_count": 12,
            "error_count": 2,
            "rate_limited_count": 0,
            "avg_latency_ms": 88.7,
        }
    ]
    ser = MCPUsageTimelineSerializer(data=rows, many=True)
    assert ser.is_valid(), ser.errors
