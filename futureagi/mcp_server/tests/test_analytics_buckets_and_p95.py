"""Unit tests for MCP analytics SQL buckets, p50/p95 latency, and bounded sampling."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from mcp_server.serializers.usage import (
    MCPUsageSummarySerializer,
    MCPUsageTimelineSerializer,
)
from mcp_server.views.analytics import (
    MAX_LATENCY_PERCENTILE_SAMPLE,
    MCPAnalyticsSummaryView,
    MCPAnalyticsTimelineView,
    _bounded_latency_percentiles,
    _compute_percentiles,
)


def test_compute_percentiles_handles_empty_single_and_sorted_samples():
    assert _compute_percentiles([]) == {0.5: 0.0, 0.95: 0.0}
    assert _compute_percentiles([42]) == {0.5: 42.0, 0.95: 42.0}
    pcts = _compute_percentiles(list(range(1, 101)))
    assert pcts[0.5] == 50.5
    assert pcts[0.95] == 95.0


def test_bounded_latency_percentiles_caps_sample_slice():
    qs = MagicMock()
    sliced = MagicMock()
    sliced.__getitem__.return_value = [10, 20, 30, 40, 100]
    qs.order_by.return_value.values_list.return_value = sliced

    p50, p95 = _bounded_latency_percentiles(qs)
    assert p50 == 30.0
    assert p95 == 88.0
    sliced.__getitem__.assert_called_once_with(
        slice(None, MAX_LATENCY_PERCENTILE_SAMPLE)
    )


def test_mcp_analytics_summary_returns_p50_p95_error_count_and_buckets():
    bucket_ts = datetime(2026, 12, 11, 9, 0, 0, tzinfo=UTC)
    usage_qs = MagicMock()
    usage_qs.aggregate.return_value = {
        "total_calls": 40,
        "avg_latency_ms": 125.44,
        "error_count": 4,
        "rate_limited_count": 0,
    }
    sliced = MagicMock()
    sliced.__getitem__.return_value = [50, 100, 150, 200, 400]
    usage_qs.exclude.return_value = usage_qs
    usage_qs.order_by.return_value.values_list.return_value = sliced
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
