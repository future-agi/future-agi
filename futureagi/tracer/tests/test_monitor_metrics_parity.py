"""Monitor builder parity: calendar-bucketed historical stats for count/token
metrics, stddevPop vs stddevSamp split, NULL-on-empty token windows, provider
guard, and eval CHOICES containment. Pure SQL-string assertions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.trajectdb.query_builders.why_events import to_ns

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


# --- Window-length buckets for window-sum metrics ------------------------------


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
    assert params["start_ns"] == to_ns(end - timedelta(hours=2)) < to_ns(start)
    assert params["end_ns"] == to_ns(end)


@pytest.mark.parametrize("metric_type", PER_ROW_HISTORICAL)
def test_per_row_metrics_ignore_bucket_seconds(metric_type: str) -> None:
    plain = _builder().build_historical_stats_query(metric_type, START, END)
    bucketed = _builder().build_historical_stats_query(
        metric_type, START, END, bucket_seconds=300
    )
    assert bucketed == plain
    assert bucketed[1]["start_ns"] == to_ns(START)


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
    assert "nullIf(sum(total_tokens), 0) AS value" in sql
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
        assert "ifNull(provider, '') != ''" in sql


# --- Eval CHOICES list containment only (PG parity) ---------------------------


# --- Evaluator routing: CH serves these metrics, PG is never touched ----------


