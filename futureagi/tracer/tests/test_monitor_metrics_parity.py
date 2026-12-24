"""Monitor builder parity: calendar-bucketed historical stats for count/token
metrics, stddevPop vs stddevSamp split, NULL-on-empty token windows, provider
guard, and eval CHOICES containment. Pure SQL-string assertions."""

from __future__ import annotations

import calendar
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
    _hour_floor,
)

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-2222-2222-222222222222"
START = datetime(2026, 8, 1, tzinfo=UTC)
END = datetime(2026, 8, 8, tzinfo=UTC)
_WINDOW_BUCKET_SQL = (
    "intDiv(%(bucket_end_epoch)s - 1 - toUnixTimestamp(start_time), %(bucket_seconds)s)"
)

TIME_AGGREGATED = [
    MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    MonitorMetricTypeChoices.TOKEN_USAGE,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
    MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
]
PER_ROW_HISTORICAL = [
    MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING,
    MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES,
    MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES,
    MonitorMetricTypeChoices.LLM_API_FAILURE_RATES,
    MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
    MonitorMetricTypeChoices.LLM_RESPONSE_TIME,
]


def _builder(eval_output_type: str | None = None) -> MonitorMetricsQueryBuilder:
    return MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID if eval_output_type else None,
        eval_output_type=eval_output_type,
        threshold_metric_value="Good" if eval_output_type == "CHOICES" else None,
    )


# --- Calendar-bucketed historical stats for count/token metrics ---------------


@pytest.mark.parametrize(
    "interval_kind,bucket_fn",
    [
        ("minute", "toStartOfMinute"),
        ("hour", "toStartOfHour"),
        ("day", "toStartOfDay"),
        ("month", "toStartOfMonth"),
    ],
)
@pytest.mark.parametrize("metric_type", TIME_AGGREGATED)
def test_time_aggregated_historical_buckets_calendar(
    metric_type: str, interval_kind: str, bucket_fn: str
) -> None:
    sql, _ = _builder().build_historical_stats_query(
        metric_type, START, END, interval_kind=interval_kind
    )
    # Event time: buckets share the window's axis, so no out-of-window bucket.
    assert f"{bucket_fn}(start_time) AS bucket_ts" in sql
    assert "GROUP BY bucket_ts" in sql
    # Sample stddev here (old path used statistics.stdev), collapsed to 0.
    assert "stddevSamp(bucket_value)" in sql
    assert "coalesce(ifNotFinite(avg(bucket_value), 0), 0)" in sql


def test_time_aggregated_historical_agg_per_metric() -> None:
    sql_err, _ = _builder().build_historical_stats_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END, interval_kind="hour"
    )
    assert "countIf(status = 'ERROR') AS bucket_value" in sql_err
    sql_tok, _ = _builder().build_historical_stats_query(
        MonitorMetricTypeChoices.TOKEN_USAGE, START, END, interval_kind="hour"
    )
    # No-token buckets excluded (v2 total_tokens is non-Nullable, PG NULL -> 0).
    assert "nullIf(sum(total_tokens), 0) AS bucket_value" in sql_tok


def test_time_aggregated_historical_defaults_to_hour() -> None:
    sql, _ = _builder().build_historical_stats_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
    )
    assert "toStartOfHour(start_time) AS bucket_ts" in sql


# --- Window-length buckets for window-sum metrics ------------------------------


@pytest.mark.parametrize(
    "metric_type",
    [MonitorMetricTypeChoices.COUNT_OF_ERRORS, MonitorMetricTypeChoices.TOKEN_USAGE],
)
@pytest.mark.parametrize("tz", ["UTC", "Asia/Kolkata"])
def test_window_sum_baseline_buckets_by_alert_window(
    metric_type: str, tz: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        end = datetime(2026, 8, 8, 14, 37, 12, 345678, tzinfo=UTC)
        start = end - timedelta(minutes=63)
        sql, params = _builder().build_historical_stats_query(
            metric_type, start, end, interval_kind="minute", bucket_seconds=300
        )
    finally:
        monkeypatch.undo()
        time.tzset()

    end_naive = datetime(2026, 8, 8, 14, 37, 12)
    assert f"{_WINDOW_BUCKET_SQL} AS bucket_ts" in sql
    assert "toStartOfMinute" not in sql
    assert params["bucket_seconds"] == 300
    assert params["bucket_end_epoch"] == calendar.timegm(end_naive.timetuple())
    # 63 min holds 12 whole 5-min windows; the 3-min oldest remainder is dropped.
    assert params["end_time"] == end_naive
    assert params["start_time"] == end_naive - timedelta(minutes=60)
    assert params["start_time"].tzinfo is None
    # Scan bounds follow the clamped range.
    assert params["start_date"] == params["start_time"]
    assert params["final_scan_start_time"] == _hour_floor(params["start_time"])


def test_window_sum_baseline_widens_short_range_to_one_window() -> None:
    end = datetime(2026, 8, 8, 14, 30, tzinfo=UTC)
    start = end - timedelta(minutes=60)
    _, params = _builder().build_historical_stats_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS,
        start,
        end,
        interval_kind="hour",
        bucket_seconds=7200,
    )
    end_naive = end.replace(tzinfo=None)
    assert params["start_time"] == end_naive - timedelta(hours=2)
    assert params["final_scan_start_time"] < start.replace(tzinfo=None)


@pytest.mark.parametrize(
    ("metric_type", "bucket_fn"),
    [
        (MonitorMetricTypeChoices.DAILY_COST, "toStartOfDay"),
        (MonitorMetricTypeChoices.DAILY_TOKENS_SPENT, "toStartOfDay"),
        (MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT, "toStartOfMonth"),
    ],
)
def test_calendar_metrics_get_no_baseline_bucket(
    metric_type: str, bucket_fn: str
) -> None:
    """DAILY / MONTHLY metrics keep calendar buckets: the caller's rule gives
    them no window bucket, and without one the builder buckets by calendar."""
    from tracer.models.monitor import UserAlertMonitor
    from tracer.utils.monitor import get_baseline_bucket_seconds, get_interval_kind

    monitor = UserAlertMonitor(metric_type=metric_type, alert_frequency=5)
    bucket_seconds = get_baseline_bucket_seconds(monitor)
    assert bucket_seconds is None
    sql, params = _builder().build_historical_stats_query(
        metric_type,
        START,
        END,
        interval_kind=get_interval_kind(monitor),
        bucket_seconds=bucket_seconds,
    )
    assert f"{bucket_fn}(start_time) AS bucket_ts" in sql
    assert "bucket_seconds" not in params
    assert params["start_time"] == START.replace(tzinfo=None)


@pytest.mark.parametrize("metric_type", TIME_AGGREGATED)
def test_builder_applies_any_given_bucket_seconds(metric_type: str) -> None:
    """The builder does not pick metrics: a given window bucket applies to
    every bucketed metric."""
    sql, params = _builder().build_historical_stats_query(
        metric_type, START, END, interval_kind="day", bucket_seconds=300
    )
    assert f"{_WINDOW_BUCKET_SQL} AS bucket_ts" in sql
    assert params["bucket_seconds"] == 300


@pytest.mark.parametrize("metric_type", PER_ROW_HISTORICAL)
def test_per_row_metrics_ignore_bucket_seconds(metric_type: str) -> None:
    _, params = _builder().build_historical_stats_query(
        metric_type, START, END, bucket_seconds=300
    )
    assert "bucket_seconds" not in params
    assert params["start_time"] == START.replace(tzinfo=None)


# --- stddevPop for per-row + eval stats (PG StdDev is population) -------------


@pytest.mark.parametrize("metric_type", PER_ROW_HISTORICAL)
def test_per_row_historical_uses_population_stddev(metric_type: str) -> None:
    sql, _ = _builder().build_historical_stats_query(metric_type, START, END)
    assert "stddevPop(" in sql
    assert "stddevSamp" not in sql


def test_eval_stats_use_population_stddev() -> None:
    sql, _ = _builder(eval_output_type="SCORE").build_historical_stats_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    assert "stddevPop(" in sql
    assert "stddevSamp" not in sql


# --- No-token window yields NULL, not 0 ---------------------------------------


@pytest.mark.parametrize(
    "metric_type",
    [
        MonitorMetricTypeChoices.TOKEN_USAGE,
        MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
        MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
    ],
)
def test_token_value_null_on_empty_window(metric_type: str) -> None:
    sql, _ = _builder().build_metric_value_query(metric_type, START, END)
    assert "CASE WHEN countIf(total_tokens != 0) = 0 THEN NULL" in sql
    assert "sum(total_tokens)" in sql


# --- Provider guard (v2 provider is non-Nullable; '' means no provider) -------


def test_provider_guard_excludes_empty_string_only() -> None:
    for sql, _ in (
        _builder().build_metric_value_query(
            MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES, START, END
        ),
        _builder().build_historical_stats_query(
            MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES, START, END
        ),
        _builder().build_time_series_query(
            MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES, START, END, 3600
        ),
    ):
        assert "provider != ''" in sql
        assert "provider IS NOT NULL" not in sql


# --- Eval CHOICES list containment only (PG parity) ---------------------------


def test_eval_choices_no_output_str_fallback() -> None:
    sql, _ = _builder(eval_output_type="CHOICES").build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    assert "has(JSONExtract(output_str_list, 'Array(String)'), %(choice_val)s)" in sql
    assert "OR output_str" not in sql


# --- Evaluator routing: CH serves these metrics, PG is never touched ----------


class TestHistoricalStatsRouting:
    """Pin the _get_historical_stats routing hunk: the four time-aggregated
    metrics are served by the CH builder with the monitor's interval_kind,
    and ObservationSpan (the dropped span table) is never queried."""

    @pytest.mark.parametrize(
        ("metric_type", "frequency", "bucket_fn", "window_seconds"),
        [
            # Window-sum metrics: one baseline bucket per alert window.
            (MonitorMetricTypeChoices.COUNT_OF_ERRORS, 60, _WINDOW_BUCKET_SQL, 3600),
            (MonitorMetricTypeChoices.TOKEN_USAGE, 5, _WINDOW_BUCKET_SQL, 300),
            # DAILY / MONTHLY keep calendar buckets.
            (MonitorMetricTypeChoices.DAILY_TOKENS_SPENT, 60, "toStartOfDay", None),
            (MonitorMetricTypeChoices.DAILY_COST, 5, "toStartOfDay", None),
            (
                MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
                60,
                "toStartOfMonth",
                None,
            ),
        ],
    )
    def test_ch_route_passes_interval_kind_and_skips_pg(
        self,
        metric_type: str,
        frequency: int,
        bucket_fn: str,
        window_seconds: int | None,
    ) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from tracer.models.monitor import UserAlertMonitor
        from tracer.utils import monitor as monitor_utils

        monitor = UserAlertMonitor(
            project_id=PROJECT_ID,
            metric_type=metric_type,
            alert_frequency=frequency,
            filters={},
        )
        captured: dict[str, Any] = {}

        class _Svc:
            def execute_ch_query(self, query, params, **kwargs):
                captured["query"] = query
                captured["params"] = params
                return SimpleNamespace(data=[{"mean": 4.2, "stddev": 1.1}])

        with mock.patch.object(monitor_utils, "AnalyticsQueryService", _Svc):
            mean, stddev = monitor_utils._get_historical_stats(monitor, START, END)

        assert (mean, stddev) == (4.2, 1.1)
        # The bucketing derived from the monitor reaches the query.
        if window_seconds is None:
            assert f"{bucket_fn}(start_time) AS bucket_ts" in captured["query"]
            assert "bucket_seconds" not in captured["params"]
        else:
            assert f"{bucket_fn} AS bucket_ts" in captured["query"]
            assert captured["params"]["bucket_seconds"] == window_seconds
        # PG path is gone structurally: the module no longer imports the
        # dropped span table at all.
        assert not hasattr(monitor_utils, "ObservationSpan")
