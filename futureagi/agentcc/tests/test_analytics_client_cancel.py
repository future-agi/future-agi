"""Tests verifying client-cancelled (HTTP 499) requests are excluded from gateway error rates."""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

from agentcc.models import AgentccRequestLog
from agentcc.services.analytics import (
    _ANALYTICS_ERROR_Q,
    get_error_breakdown,
    get_model_comparison,
    get_overview_kpis,
    get_usage_timeseries,
)


def test_analytics_error_filter_excludes_http_499():
    """Unit check: _ANALYTICS_ERROR_Q compiles with is_error AND NOT status_code = 499."""
    sql = str(AgentccRequestLog.no_workspace_objects.filter(_ANALYTICS_ERROR_Q).query)
    assert '"is_error"' in sql
    assert 'NOT ("agentcc_request_log"."status_code" = 499)' in sql or (
        "499" in sql and "NOT" in sql
    )


def test_overview_kpis_passes_499_exclusion_filter():
    """Unit check: get_overview_kpis aggregates error_count with _ANALYTICS_ERROR_Q."""
    now = timezone.now()
    mock_qs = MagicMock()
    filtered = MagicMock()
    mock_qs.filter.return_value = filtered
    filtered.aggregate.return_value = {
        "total_requests": 5,
        "priced_requests": 5,
        "unpriced_requests": 0,
        "total_tokens": 100,
        "total_cost": 0,
        "avg_latency_ms": 100.0,
        "error_count": 1,
        "cache_hit_count": 0,
    }
    ordered = MagicMock()
    filtered.order_by.return_value = ordered
    ordered.values_list.return_value = [100, 120]
    filtered.values.return_value.distinct.return_value.count.return_value = 1

    result = get_overview_kpis(mock_qs, now - timedelta(hours=1), now)
    assert result["error_rate"]["value"] == 20.0
    agg_kwargs = filtered.aggregate.call_args.kwargs
    assert agg_kwargs["error_count"].filter == _ANALYTICS_ERROR_Q


@pytest.mark.integration
class TestAnalyticsClientCancelledExclusion:
    def test_client_cancelled_499_excluded_from_error_metrics(self, user):
        now = timezone.now()
        org = user.organization

        # 2 successful requests
        for idx in range(2):
            AgentccRequestLog.no_workspace_objects.create(
                organization=org,
                request_id=f"req-ok-{idx}",
                model="gpt-4o-mini",
                provider="openai",
                started_at=now - timedelta(minutes=10),
                latency_ms=120,
                status_code=200,
                is_error=False,
            )

        # 2 client-cancelled requests logged as 499 (even if ingested with is_error=True)
        for idx in range(2):
            AgentccRequestLog.no_workspace_objects.create(
                organization=org,
                request_id=f"req-cancel-{idx}",
                model="gpt-4o-mini",
                provider="openai",
                started_at=now - timedelta(minutes=8),
                latency_ms=250,
                status_code=499,
                is_error=True,
                error_message="context canceled",
            )

        # 1 real server error (500)
        AgentccRequestLog.no_workspace_objects.create(
            organization=org,
            request_id="req-err-500",
            model="gpt-4o-mini",
            provider="openai",
            started_at=now - timedelta(minutes=5),
            latency_ms=300,
            status_code=500,
            is_error=True,
            error_message="upstream failure",
        )

        qs = AgentccRequestLog.no_workspace_objects.filter(organization=org)
        period_start = now - timedelta(hours=1)
        period_end = now + timedelta(minutes=1)

        kpis = get_overview_kpis(qs, period_start, period_end)
        # 1 true error out of 5 total requests = 20.0% (not 3/5 = 60.0%)
        assert kpis["total_requests"]["value"] == 5
        assert kpis["error_rate"]["value"] == 20.0

        ts = get_usage_timeseries(qs, period_start, period_end, granularity="hour")
        assert sum(row["error_count"] for row in ts["series"]) == 1

        breakdown = get_error_breakdown(
            qs, period_start, period_end, granularity="hour"
        )
        assert breakdown["total_errors"] == 1
        assert breakdown["overall_error_rate"] == 20.0
        assert [row["name"] for row in breakdown["breakdown"]] == ["500"]

        comparison = get_model_comparison(qs, period_start, period_end)
        assert len(comparison["models"]) == 1
        assert comparison["models"][0]["error_rate"] == 20.0
