"""Anomaly band helpers: settings fallback, which periods count, the verdict."""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.utils.monitor_anomaly import (
    ANOMALY,
    INSUFFICIENT_HISTORY,
    NORMAL,
    anomaly_settings,
    evaluate_anomaly,
    evaluate_total_anomaly,
    full_period_values,
    max_history_periods,
    max_rolling_periods,
)

HOUR = 3600
MONTH = 30 * 24 * HOUR


def _settings(
    k: float | None, periods: int | None, period_seconds: int = HOUR
) -> tuple[float, int]:
    return anomaly_settings(
        k,
        periods,
        period_seconds,
        default_std_multiplier=3.0,
        default_history_periods=7,
    )


@pytest.mark.parametrize("k", [None, math.nan, math.inf, 0.05, 51.0])
def test_out_of_range_multiplier_falls_back_to_the_default(k: float | None) -> None:
    assert _settings(k, 7) == (3.0, 7)


@pytest.mark.parametrize("k", [0.1, 50.0])
def test_multiplier_at_the_range_edges_is_kept(k: float) -> None:
    assert _settings(k, 7) == (k, 7)


@pytest.mark.parametrize("periods", [None, 0, 1, 2])
def test_too_few_periods_fall_back_to_the_default(periods: int | None) -> None:
    assert _settings(2.0, periods) == (2.0, 7)


@pytest.mark.parametrize("periods", [3, 7])
def test_periods_in_range_are_kept(periods: int) -> None:
    assert _settings(2.0, periods) == (2.0, periods)


def test_periods_are_capped_at_the_history_limit() -> None:
    assert max_history_periods(HOUR) == 90
    assert _settings(2.0, 500) == (2.0, 90)
    # Three 30-day periods reach the 90-day limit.
    assert _settings(2.0, 7, MONTH) == (2.0, 3)


def test_rolling_monthly_totals_fit_the_history_limit() -> None:
    # The window's 30 days, one day of alignment and 59 daily buckets: at most
    # 30 periods, read as periods + 29 days.
    assert max_rolling_periods(MONTH, 24 * HOUR) == 30


def test_total_band_is_the_prediction_interval_of_a_sum_of_days() -> None:
    # Days alternating 80 and 120: mean 100, sample std sqrt(14400 / 35).
    days = [80.0, 120.0] * 18
    std = math.sqrt(14400 / 35) * math.sqrt(30 + 30**2 / 36)
    result = evaluate_total_anomaly(3300.0, days, 30, 3.0, "greater_than")
    assert result.state == NORMAL
    assert result.mean == pytest.approx(3000.0)
    assert result.std == pytest.approx(std)
    assert result.upper == pytest.approx(3000.0 + 3 * std)
    assert result.count == 36
    assert evaluate_total_anomaly(3500.0, days, 30, 3.0, "greater_than").state == (
        ANOMALY
    )


def test_total_band_counts_days_without_spend_as_zero() -> None:
    days = [None, 60.0] * 15
    result = evaluate_total_anomaly(900.0, days, 30, 3.0, "greater_than")
    assert result.count == 30
    assert result.mean == pytest.approx(900.0)


def test_total_band_needs_a_window_of_days() -> None:
    result = evaluate_total_anomaly(5000.0, [100.0] * 29, 30, 3.0, "greater_than")
    assert result.state == INSUFFICIENT_HISTORY
    assert result.count == 29


START = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
END = START + timedelta(hours=6)
HISTORY = [10.0, 12.0, 11.0, 9.0, 13.0]  # mean 11, sample std sqrt(2.5)


def _row(hour: int, value: float | None) -> dict:
    # ClickHouse returns naive UTC bucket timestamps.
    return {"timestamp": datetime(2026, 1, 10, hour, 0), "value": value}


def test_zero_fill_counts_missing_periods_after_the_first_row() -> None:
    rows = [_row(1, 4), _row(3, 2)]
    values = full_period_values(rows, START, END, HOUR, zero_fill=True)
    # Hour 0 comes before any data and stays unknown; hours 2, 4 and 5 are 0.
    assert values == [4, 0.0, 2, 0.0, 0.0]


def test_null_bucket_stays_none_and_the_band_ignores_it() -> None:
    # A token or cost bucket with no spend is NULL from ClickHouse.
    rows = [_row(1, None), _row(2, 30)]
    assert full_period_values(rows, START, END, HOUR) == [None, 30]
    result = evaluate_anomaly(20.0, [None, *HISTORY], 3.0, "greater_than")
    assert result.count == 5
    assert result.mean == pytest.approx(11.0)


def test_without_zero_fill_missing_periods_are_skipped() -> None:
    rows = [_row(1, 4), _row(3, 0), _row(6, 9)]
    # Hour 6 ends after END: a partial period is left out.
    assert full_period_values(rows, START, END, HOUR) == [4, 0]


def test_value_above_the_band_is_an_anomaly() -> None:
    result = evaluate_anomaly(20.0, HISTORY, 3.0, "greater_than")
    assert result.state == ANOMALY
    assert result.mean == pytest.approx(11.0)
    assert result.upper == pytest.approx(11.0 + 3 * math.sqrt(2.5))
    assert result.edge == result.upper
    assert result.count == 5


def test_value_below_the_band_is_an_anomaly() -> None:
    result = evaluate_anomaly(3.0, HISTORY, 3.0, "less_than")
    assert result.state == ANOMALY
    assert result.lower == pytest.approx(11.0 - 3 * math.sqrt(2.5))
    assert result.edge == result.lower


def test_value_inside_the_band_is_normal() -> None:
    assert evaluate_anomaly(12.0, HISTORY, 3.0, "greater_than").state == NORMAL


def test_fewer_than_three_periods_is_insufficient_history() -> None:
    result = evaluate_anomaly(20.0, [10.0, 12.0], 3.0, "greater_than")
    assert result.state == INSUFFICIENT_HISTORY
    assert result.upper is None
    assert result.count == 2


def _series_sql(metric_type: str, **kwargs: bool) -> str:
    builder = MonitorMetricsQueryBuilder(project_id=str(uuid.UUID(int=1)))
    query, _ = builder.build_time_series_query(metric_type, START, END, HOUR, **kwargs)
    return query


TOKENS = MonitorMetricTypeChoices.TOKEN_USAGE.value
COST = MonitorMetricTypeChoices.DAILY_COST.value
NULL_TOKENS = "nullIf(sum(total_tokens), 0) AS value"
NULL_COST = (
    "CASE WHEN countIf(cost != 0) = 0 THEN NULL ELSE sum(toFloat64(cost)) END AS value"
)


def test_graph_series_sums_spend_as_before() -> None:
    tokens = _series_sql(TOKENS)
    cost = _series_sql(COST)
    assert "sum(total_tokens) AS value" in tokens
    assert NULL_TOKENS not in tokens
    assert "sum(toFloat64(cost)) AS value" in cost
    assert "countIf(cost != 0)" not in cost


def test_anomaly_series_has_no_value_for_a_bucket_without_spend() -> None:
    assert NULL_TOKENS in _series_sql(TOKENS, null_on_no_spend=True)
    assert NULL_COST in _series_sql(COST, null_on_no_spend=True)
    # Other metrics are unchanged by the flag.
    errors = MonitorMetricTypeChoices.COUNT_OF_ERRORS.value
    assert _series_sql(errors, null_on_no_spend=True) == _series_sql(errors)
