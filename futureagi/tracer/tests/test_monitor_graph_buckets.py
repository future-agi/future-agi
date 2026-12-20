from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tracer.models.monitor import (
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
)
from tracer.utils.monitor_graphs import (
    _get_frequency_seconds,
    _get_graph_bucket_seconds,
    get_graph_data,
    get_percentage_change_metric_graph_data,
    get_static_metric_graph_data,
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


def test_graph_bucket_adapts_for_today_7d_30d_and_90d_while_keeping_eval_frequency():
    monitor = _make_monitor(alert_frequency=5)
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
    hourly_monitor = _make_monitor(alert_frequency=60)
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


def test_static_and_percentage_change_graph_queries_pass_adapted_bucket_size():
    end = datetime(2026, 8, 8, 0, 0, tzinfo=UTC)
    start_7d = end - timedelta(days=7)

    fake_builder = MagicMock()
    fake_builder.build_time_series_query.return_value = ("SELECT 1", {})
    fake_analytics = MagicMock()
    fake_analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[{"timestamp": start_7d, "value": 42}]
    )

    static_monitor = _make_monitor(alert_frequency=5)
    with (
        patch(
            "tracer.utils.monitor_graphs._build_monitor_graph_ch_builder",
            return_value=fake_builder,
        ),
        patch(
            "tracer.utils.monitor_graphs.AnalyticsQueryService",
            return_value=fake_analytics,
        ),
    ):
        rows = get_static_metric_graph_data(static_monitor, start_7d, end)

    assert len(rows) == 1
    assert fake_builder.build_time_series_query.call_args.args[3] == 7200

    pct_monitor = _make_monitor(
        alert_frequency=5,
        threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
    )
    fake_builder.build_time_series_query.reset_mock()
    with (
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
            return_value=(10.0, 2.0),
        ),
    ):
        result = get_percentage_change_metric_graph_data(pct_monitor, start_7d, end)

    assert fake_builder.build_time_series_query.call_args.args[3] == 7200
    assert (
        result["alert_bar_data"][0]["end_timestamp"]
        == (start_7d + timedelta(seconds=7200)).isoformat()
    )


def test_get_graph_data_returns_anomaly_not_supported_for_anomaly_monitors():
    anomaly_monitor = _make_monitor(
        threshold_type=ThresholdCalculationMethodChoices.ANOMALY_DETECTION
    )
    result = get_graph_data(anomaly_monitor)
    assert result == {"graph_data": [], "reason": "anomaly_not_supported"}
