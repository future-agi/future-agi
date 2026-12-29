from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from tracer.models.monitor import (
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
)
from tracer.services.clickhouse.query_builders.base import _parse_dt
from tracer.utils.monitor import get_baseline_bucket_seconds
from tracer.utils.monitor_graphs import (
    _evaluator_percentage_band,
    _get_frequency_seconds,
    _get_graph_bucket_seconds,
    get_graph_data,
    get_percentage_change_metric_graph_data,
    get_static_metric_graph_data,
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


def test_static_and_percentage_change_graph_queries_pass_adapted_bucket_size():
    end = datetime(2026, 8, 8, 0, 0, tzinfo=UTC)
    start_7d = end - timedelta(days=7)
    fake_builder, fake_analytics = _fake_reads(start_7d)

    static_monitor = _make_monitor(
        alert_frequency=5, metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME
    )
    builder_patch, analytics_patch, _ = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch:
        rows = get_static_metric_graph_data(static_monitor, start_7d, end)

    assert len(rows) == 1
    assert fake_builder.build_time_series_query.call_args.args[3] == 7200

    pct_monitor = _make_monitor(
        alert_frequency=5,
        metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
        threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
    )
    fake_builder.build_time_series_query.reset_mock()
    builder_patch, analytics_patch, band_patch = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch, band_patch:
        result = get_percentage_change_metric_graph_data(pct_monitor, start_7d, end)

    assert fake_builder.build_time_series_query.call_args.args[3] == 7200
    assert (
        result["alert_bar_data"][0]["end_timestamp"]
        == (start_7d + timedelta(seconds=7200)).isoformat()
    )


def test_additive_static_and_percentage_graph_queries_use_alert_window_bucket():
    end = datetime(2026, 8, 8, 0, 0, tzinfo=UTC)
    start_7d = end - timedelta(days=7)
    fake_builder, fake_analytics = _fake_reads(start_7d)

    static_monitor = _make_monitor(alert_frequency=5)
    builder_patch, analytics_patch, _ = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch:
        get_static_metric_graph_data(static_monitor, start_7d, end, bucket_seconds=7200)

    assert fake_builder.build_time_series_query.call_args.args[3] == 300

    pct_monitor = _make_monitor(
        alert_frequency=5,
        threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
    )
    fake_builder.build_time_series_query.reset_mock()
    builder_patch, analytics_patch, band_patch = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch, band_patch:
        result = get_percentage_change_metric_graph_data(
            pct_monitor, start_7d, end, bucket_seconds=7200
        )

    assert fake_builder.build_time_series_query.call_args.args[3] == 300
    assert (
        result["alert_bar_data"][0]["end_timestamp"]
        == (start_7d + timedelta(seconds=7200)).isoformat()
    )


@pytest.mark.parametrize("alert_frequency", [5, 45, 120])
@pytest.mark.parametrize("metric_type", ADDITIVE_METRICS)
def test_additive_baseline_bucket_matches_graph_point(metric_type, alert_frequency):
    """The percentage band's baseline bucket is one graph point (one alert
    window), so a steady series sits on the baseline mean."""
    monitor = _make_monitor(
        alert_frequency=alert_frequency,
        metric_type=metric_type,
        threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
    )
    assert get_baseline_bucket_seconds(monitor) == _get_frequency_seconds(monitor)

    builder = MagicMock()
    builder.build_historical_stats_query.return_value = ("SELECT 1", {})
    analytics = MagicMock()
    analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[{"mean": 5.0, "stddev": 0.0}]
    )
    deadline = MagicMock()
    deadline.remaining_ms.return_value = 1000
    band = _evaluator_percentage_band(
        monitor,
        builder,
        analytics,
        datetime(2026, 8, 8, tzinfo=UTC),
        timedelta(days=1),
        deadline,
    )

    assert band == (5.0, 0.0)
    kwargs = builder.build_historical_stats_query.call_args.kwargs
    assert kwargs["bucket_seconds"] == alert_frequency * 60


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


def test_static_graph_with_naive_start_and_no_end_reads_data():
    # graph_data/preview_graph with ``start_date`` lacking a timezone and no
    # ``end_date``: the end defaults to the aware timezone.now().
    naive_start = (timezone.now() - timedelta(days=7)).replace(tzinfo=None)
    fake_builder, fake_analytics = _fake_reads(timezone.now())
    monitor = _make_monitor(
        alert_frequency=5, metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME
    )
    builder_patch, analytics_patch, _ = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch:
        rows = get_static_metric_graph_data(monitor, naive_start, None)

    assert len(rows) == 1
    assert fake_builder.build_time_series_query.call_args.args[3] == 7200


def _anomaly_graph(values, *, metric_type, start, end, operator="greater_than"):
    """The graph of an hourly anomaly monitor over ``{hour: value}``."""
    monitor = _make_monitor(
        alert_frequency=60,
        metric_type=metric_type,
        threshold_type=ThresholdCalculationMethodChoices.ANOMALY_DETECTION,
    )
    monitor.threshold_operator = operator
    monitor.anomaly_std_multiplier = 3.0
    monitor.anomaly_history_periods = 7
    builder = MagicMock()
    builder.build_time_series_query.return_value = ("SELECT 1", {})
    del builder.validate_result
    analytics = MagicMock()
    # ClickHouse answers naive UTC times.
    analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[
            {"timestamp": hour.replace(tzinfo=None), "value": value}
            for hour, value in sorted(values.items())
        ]
    )
    builder_patch, analytics_patch, _ = _patched_graph_reads(builder, analytics)
    with builder_patch, analytics_patch:
        graph = get_graph_data(monitor, start, end)
    return graph, builder


def test_anomaly_graph_judges_each_period_against_the_ones_before_it():
    start = datetime(2026, 12, 1, 12, tzinfo=UTC)
    values = {start - timedelta(hours=n): 10.0 for n in range(1, 8)}
    values |= {start: 11.0, start + timedelta(hours=1): 60.0}
    graph, builder = _anomaly_graph(
        values,
        metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
        start=start,
        end=start + timedelta(hours=2),
    )
    assert [point["value"] for point in graph["graph_data"]] == [11.0, 60.0]
    assert [bar["status"] for bar in graph["alert_bar_data"]] == ["healthy", "critical"]
    first, second = graph["alert_bar_data"]
    assert first["end_timestamp"] == second["start_timestamp"]
    # The read begins one history before the window and keeps whole periods.
    _metric, read_start, _end, seconds = builder.build_time_series_query.call_args.args
    assert (read_start, seconds) == (start - timedelta(hours=7), 3600)


def test_anomaly_graph_says_where_it_has_no_history_yet():
    start = datetime(2026, 12, 1, 12, tzinfo=UTC)
    values = {start + timedelta(hours=n): 10.0 for n in range(5)}
    graph, _ = _anomaly_graph(
        values,
        metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
        start=start,
        end=start + timedelta(hours=5),
    )
    assert [bar["status"] for bar in graph["alert_bar_data"]] == [
        "insufficient_data",
        "insufficient_data",
        "insufficient_data",
        "healthy",
        "healthy",
    ]


def test_anomaly_graph_does_not_judge_the_period_still_running():
    # Ten minutes into an hour, a count is low because the hour is not over.
    hour = timezone.now().replace(minute=0, second=0, microsecond=0)
    values = {hour - timedelta(hours=n): 1000.0 for n in range(1, 8)} | {hour: 5.0}
    graph, _ = _anomaly_graph(
        values,
        metric_type=MonitorMetricTypeChoices.TOKEN_USAGE,
        start=hour - timedelta(hours=1),
        end=hour + timedelta(days=1),
        operator="less_than",
    )
    assert [bar["status"] for bar in graph["alert_bar_data"]] == [
        "healthy",
        "insufficient_data",
    ]


def test_anomaly_graph_is_empty_without_data():
    now = timezone.now()
    graph, _ = _anomaly_graph(
        {},
        metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
        start=now - timedelta(days=1),
        end=now,
    )
    assert graph == {"graph_data": [], "alert_bar_data": []}


def test_additive_static_graph_folds_to_display_buckets():
    start = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(days=90)
    spike_ts = start + timedelta(days=10, hours=6, minutes=25)
    raw_rows = []
    cur = start
    while cur < end:
        raw_rows.append({"timestamp": cur, "value": 50 if cur == spike_ts else 1})
        cur += timedelta(minutes=5)

    fake_builder = MagicMock()
    fake_builder.build_time_series_query.return_value = ("SELECT 1", {})
    fake_analytics = MagicMock()
    fake_analytics.execute_ch_query.return_value = SimpleNamespace(data=raw_rows)

    monitor = _make_monitor(
        alert_frequency=5, metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS
    )
    builder_patch, analytics_patch, _ = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch:
        rows = get_static_metric_graph_data(monitor, start, end, bucket_seconds=86400)

    assert fake_builder.build_time_series_query.call_args.args[3] == 300
    assert len(rows) == 90
    assert len(rows) <= 96
    day10_iso = (start + timedelta(days=10)).isoformat()
    by_ts = {row["timestamp"]: row["value"] for row in rows}
    assert by_ts[day10_iso] == 50
    for ts, val in by_ts.items():
        if ts != day10_iso:
            assert val == 1


def test_additive_less_than_graph_keeps_lowest_window():
    start = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(days=90)
    day_start = start + timedelta(days=3)
    raw_rows = [
        {"timestamp": day_start, "value": 5},
        {"timestamp": day_start + timedelta(minutes=5), "value": 0},
        {"timestamp": day_start + timedelta(minutes=10), "value": 5},
    ]

    fake_builder = MagicMock()
    fake_builder.build_time_series_query.return_value = ("SELECT 1", {})
    fake_analytics = MagicMock()
    fake_analytics.execute_ch_query.return_value = SimpleNamespace(data=raw_rows)

    monitor = _make_monitor(
        alert_frequency=5, metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS
    )
    monitor.threshold_operator = ComparisonOperatorChoices.LESS_THAN
    builder_patch, analytics_patch, _ = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch:
        rows = get_static_metric_graph_data(monitor, start, end, bucket_seconds=86400)

    assert len(rows) == 1
    assert rows[0] == {"timestamp": day_start.isoformat(), "value": 0}


def test_additive_percentage_graph_folds_bars_to_worst_status():
    start = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(days=7)
    raw_rows = [
        {"timestamp": start, "value": 10},
        {"timestamp": start + timedelta(minutes=5), "value": 15},
        {"timestamp": start + timedelta(minutes=10), "value": 10},
        {"timestamp": start + timedelta(hours=2), "value": 10},
    ]

    fake_builder = MagicMock()
    fake_builder.build_time_series_query.return_value = ("SELECT 1", {})
    fake_analytics = MagicMock()
    fake_analytics.execute_ch_query.return_value = SimpleNamespace(data=raw_rows)

    monitor = _make_monitor(
        alert_frequency=5,
        metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
        threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
    )
    builder_patch, analytics_patch, band_patch = _patched_graph_reads(
        fake_builder, fake_analytics, band=(10.0, 2.0)
    )
    with builder_patch, analytics_patch, band_patch:
        result = get_percentage_change_metric_graph_data(
            monitor, start, end, bucket_seconds=7200
        )

    assert fake_builder.build_time_series_query.call_args.args[3] == 300
    graph_data = result["graph_data"]
    alert_bar_data = result["alert_bar_data"]
    assert len(graph_data) == len(alert_bar_data) == 2
    assert len(graph_data) <= 96
    assert graph_data[0] == {"timestamp": start.isoformat(), "value": 15}
    assert alert_bar_data[0] == {
        "start_timestamp": start.isoformat(),
        "end_timestamp": (start + timedelta(seconds=7200)).isoformat(),
        "status": "critical",
    }
    assert alert_bar_data[1]["status"] == "healthy"


def test_non_additive_graph_rows_unchanged():
    start = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(days=7)
    raw_rows = [
        {"timestamp": start + timedelta(minutes=3), "value": 12.5},
        {"timestamp": start + timedelta(hours=2, minutes=7), "value": 18.0},
    ]

    fake_builder = MagicMock()
    fake_builder.build_time_series_query.return_value = ("SELECT 1", {})
    fake_analytics = MagicMock()
    fake_analytics.execute_ch_query.return_value = SimpleNamespace(data=raw_rows)

    monitor = _make_monitor(
        alert_frequency=5, metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME
    )
    builder_patch, analytics_patch, _ = _patched_graph_reads(
        fake_builder, fake_analytics
    )
    with builder_patch, analytics_patch:
        rows = get_static_metric_graph_data(monitor, start, end)

    assert rows == [
        {"timestamp": raw_rows[0]["timestamp"].isoformat(), "value": 12.5},
        {"timestamp": raw_rows[1]["timestamp"].isoformat(), "value": 18.0},
    ]


def test_parse_dt_normalizes_utc_iso_with_milliseconds_to_naive_utc():
    expected = datetime(2026, 12, 23, 8, 0, 0)
    assert _parse_dt("2026-12-23T08:00:00.000Z") == expected
    assert _parse_dt(datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)) == expected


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
