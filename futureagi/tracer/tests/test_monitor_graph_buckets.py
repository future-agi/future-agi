from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.models.monitor import (
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
)
from tracer.utils.monitor_graphs import (
    _get_frequency_seconds,
    _get_graph_bucket_seconds,
    get_graph_data,
)

# Metrics whose graph point is a sum/count over the bucket: one bucket must
# stay one alert window so the value is comparable with the thresholds.
ADDITIVE_METRICS = (
    MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    MonitorMetricTypeChoices.TOKEN_USAGE,
)


def _make_monitor(
    *,
    alert_frequency=5,
    metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    threshold_type=ThresholdCalculationMethodChoices.STATIC,
    auto_threshold_time_window=60,
):
    return SimpleNamespace(
        alert_frequency=alert_frequency,
        metric_type=metric_type,
        threshold_type=threshold_type,
        threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
        critical_threshold_value=10.0,
        warning_threshold_value=5.0,
        auto_threshold_time_window=auto_threshold_time_window,
    )


def _patched_graph_reads(fake_builder, fake_analytics, band=(10.0, 2.0)):
    return (
        patch(
            "tracer.utils.monitor_graphs._build_monitor_graph_ch_builder",
            return_value=fake_builder,
        ),
        patch(
            "tracer.utils.monitor_graphs.AnalyticsQueryService",
            return_value=fake_analytics,
        ),
        patch(
            "tracer.utils.monitor_graphs._evaluator_percentage_band",
            return_value=band,
        ),
    )


def _fake_reads(first_ts):
    fake_builder = MagicMock()
    fake_builder.build_time_series_query.return_value = ("SELECT 1", {})
    fake_analytics = MagicMock()
    fake_analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[{"timestamp": first_ts, "value": 42}]
    )
    return fake_builder, fake_analytics


def test_graph_bucket_adapts_for_today_7d_30d_and_90d_while_keeping_eval_frequency():
    monitor = _make_monitor(
        alert_frequency=5, metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME
    )
    end = datetime(2026, 8, 30, 0, 0, tzinfo=UTC)

    # Alert evaluation frequency stays at 5m (300s).
    assert _get_frequency_seconds(monitor) == 300

    # Short 2h window keeps 5m buckets.
    assert _get_graph_bucket_seconds(monitor, end - timedelta(hours=2), end) == 300
    # Today (24h) adapts to 15m buckets.
    assert _get_graph_bucket_seconds(monitor, end - timedelta(days=1), end) == 900
    # 7D adapts to 2h buckets (does not collapse into 5m buckets).
    assert _get_graph_bucket_seconds(monitor, end - timedelta(days=7), end) == 7200
    # 30D adapts to 12h buckets.
    assert _get_graph_bucket_seconds(monitor, end - timedelta(days=30), end) == 43200
    # 90D adapts to 1d buckets.
    assert _get_graph_bucket_seconds(monitor, end - timedelta(days=90), end) == 86400


def test_graph_bucket_never_shrinks_below_monitor_base_frequency():
    hourly_monitor = _make_monitor(
        alert_frequency=60, metric_type=MonitorMetricTypeChoices.LLM_RESPONSE_TIME
    )
    daily_monitor = _make_monitor(
        alert_frequency=5,
        metric_type=MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
    )
    end = datetime(2026, 8, 10, 0, 0, tzinfo=UTC)

    # 24h range for a 60m monitor stays at 3600s, not 900s.
    assert (
        _get_graph_bucket_seconds(hourly_monitor, end - timedelta(days=1), end) == 3600
    )
    # 7D range for a 60m monitor scales up to 7200s.
    assert (
        _get_graph_bucket_seconds(hourly_monitor, end - timedelta(days=7), end) == 7200
    )
    # Daily token monitor keeps 1-day floor on 7D range.
    assert (
        _get_graph_bucket_seconds(daily_monitor, end - timedelta(days=7), end) == 86400
    )


@pytest.mark.parametrize("metric_type", ADDITIVE_METRICS)
@pytest.mark.parametrize("days", [1, 7, 30, 90])
def test_additive_metric_graph_bucket_stays_one_alert_window(metric_type, days):
    # A 5-min count/token monitor: each point must be one 5-min window's
    # sum, not the sum of 24 windows (7D) drawn against a 5-min threshold.
    monitor = _make_monitor(alert_frequency=5, metric_type=metric_type)
    end = datetime(2026, 8, 30, 0, 0, tzinfo=UTC)
    start = end - timedelta(days=days)

    assert _get_graph_bucket_seconds(monitor, start, end) == 300
    # The UI's range-derived bucket_seconds (7200 for 7D) must not widen it.
    assert (
        _get_graph_bucket_seconds(monitor, start, end, requested_bucket_seconds=7200)
        == 300
    )


@pytest.mark.parametrize("days", [1, 7, 90])
@pytest.mark.parametrize(
    "metric_type",
    [
        MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
        MonitorMetricTypeChoices.DAILY_COST,
    ],
)
def test_daily_spend_metrics_graph_one_day_per_point(metric_type, days):
    # DAILY_* monitors compare a trailing-day sum with their threshold, so a
    # 5-min DAILY_COST monitor graphs daily sums, not 5-min (or 2h) sums.
    monitor = _make_monitor(alert_frequency=5, metric_type=metric_type)
    end = datetime(2026, 8, 30, 0, 0, tzinfo=UTC)
    start = end - timedelta(days=days)

    assert _get_frequency_seconds(monitor) == 86400
    assert _get_graph_bucket_seconds(monitor, start, end) == 86400
    assert (
        _get_graph_bucket_seconds(monitor, start, end, requested_bucket_seconds=7200)
        == 86400
    )


def test_monthly_spend_metric_keeps_its_trailing_window_bucket():
    end = datetime(2026, 8, 30, 0, 0, tzinfo=UTC)
    monthly = _make_monitor(metric_type=MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT)

    assert (
        _get_graph_bucket_seconds(monthly, end - timedelta(days=400), end) == 30 * 86400
    )


@pytest.mark.parametrize(
    "start,end",
    [
        # Naive start (``...T00:00:00`` from the API) with an aware end.
        (datetime(2026, 8, 1, 0, 0), datetime(2026, 8, 8, 0, 0, tzinfo=UTC)),
        # Aware start with a naive end.
        (datetime(2026, 8, 1, 0, 0, tzinfo=UTC), datetime(2026, 8, 8, 0, 0)),
    ],
)
def test_graph_bucket_accepts_mixed_naive_and_aware_bounds(start, end):
    monitor = _make_monitor(
        alert_frequency=5, metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME
    )

    assert _get_graph_bucket_seconds(monitor, start, end) == 7200


def test_get_graph_data_returns_anomaly_not_supported_for_anomaly_monitors():
    anomaly_monitor = _make_monitor(
        threshold_type=ThresholdCalculationMethodChoices.ANOMALY_DETECTION
    )
    result = get_graph_data(anomaly_monitor)
    assert result == {"graph_data": [], "reason": "anomaly_not_supported"}


@pytest.mark.django_db
def test_monitor_graph_views_parse_utc_iso_bounds_as_aware_utc(
    auth_client,
    observe_project,
):
    from tracer.models.monitor import UserAlertMonitor

    monitor = UserAlertMonitor.objects.create(
        name="UTC ISO Bounds Monitor",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        project=observe_project,
        metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
        threshold_type=ThresholdCalculationMethodChoices.STATIC,
        threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
        critical_threshold_value=10.0,
        alert_frequency=60,
    )
    start_iso = "2026-12-23T08:00:00.000Z"
    end_iso = "2026-12-24T08:00:00.000Z"
    expected_start = datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)
    expected_end = datetime(2026, 12, 24, 8, 0, 0, tzinfo=UTC)

    with patch("tracer.views.monitor.get_graph_data", return_value=[]) as mock_graph:
        resp = auth_client.get(
            f"/tracer/user-alerts/{monitor.id}/graph/",
            {"start_date": start_iso, "end_date": end_iso, "bucket_seconds": 900},
        )
        assert resp.status_code == 200, resp.data
        kwargs = mock_graph.call_args.kwargs
        assert kwargs["time_window_start"] == expected_start
        assert kwargs["time_window_end"] == expected_end

        mock_graph.reset_mock()
        preview = auth_client.post(
            f"/tracer/user-alerts/preview-graph/"
            f"?start_date={start_iso}&end_date={end_iso}&bucket_seconds=900",
            {
                "project": str(observe_project.id),
                "metric_type": MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
                "threshold_type": ThresholdCalculationMethodChoices.STATIC,
                "threshold_operator": ComparisonOperatorChoices.GREATER_THAN,
                "critical_threshold_value": 10.0,
                "alert_frequency": 60,
            },
            format="json",
        )
        assert preview.status_code == 200, preview.data
        p_kwargs = mock_graph.call_args.kwargs
        assert p_kwargs["time_window_start"] == expected_start
        assert p_kwargs["time_window_end"] == expected_end
