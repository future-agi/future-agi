"""Anomaly-detection monitors and the daily cost (USD) metric.

An anomaly monitor has no threshold levels. It keeps a rolling baseline (mean
and standard deviation of the last N comparable periods) and alerts when the
current value is outside mean +/- k * std on the side its operator names.
With too little history it does not alert and says why.

Pure Python and SQL-string assertions: no database, no ClickHouse.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from rest_framework import serializers

from tracer.models.monitor import (
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
    UserAlertMonitor,
)
from tracer.serializers.monitor import UserAlertMonitorSerializer
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.utils import monitor as monitor_mod
from tracer.utils import monitor_anomaly

GT = "greater_than"
LT = "less_than"
STABLE = [10.0, 11.0, 9.0, 10.0, 12.0, 8.0, 10.0]  # mean 10, std ~1.15
NOW = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)
PROJECT_ID = "11111111-1111-1111-1111-111111111111"


# --- Baseline math ------------------------------------------------------------


def test_the_method_and_the_cost_metric_exist() -> None:
    assert ThresholdCalculationMethodChoices.ANOMALY_DETECTION.value == (
        "anomaly_detection"
    )
    assert MonitorMetricTypeChoices.DAILY_COST.value == "daily_cost"


def test_the_model_defaults_are_k_3_and_7_periods() -> None:
    assert UserAlertMonitor._meta.get_field("anomaly_std_multiplier").default == 3.0
    assert UserAlertMonitor._meta.get_field("anomaly_history_periods").default == 7


def test_stable_series_does_not_alert() -> None:
    result = monitor_anomaly.evaluate_anomaly(10.5, STABLE, k=3.0, operator=GT)

    assert result.state == "normal"
    assert result.mean == pytest.approx(10.0)
    assert result.lower < 10.0 < result.upper


def test_spike_above_the_band_alerts_a_greater_than_monitor() -> None:
    result = monitor_anomaly.evaluate_anomaly(25.0, STABLE, k=3.0, operator=GT)

    assert result.state == "anomaly"
    assert result.upper == pytest.approx(result.mean + 3.0 * result.std)


def test_a_drop_does_not_alert_a_greater_than_monitor() -> None:
    result = monitor_anomaly.evaluate_anomaly(0.0, STABLE, k=3.0, operator=GT)

    assert result.state == "normal"


def test_a_drop_below_the_band_alerts_a_less_than_monitor() -> None:
    result = monitor_anomaly.evaluate_anomaly(0.0, STABLE, k=3.0, operator=LT)

    assert result.state == "anomaly"
    assert result.lower == pytest.approx(result.mean - 3.0 * result.std)


def test_k_widens_the_band() -> None:
    # 14 is about 3.5 std above the mean: outside k=3, inside k=5.
    assert monitor_anomaly.evaluate_anomaly(14.0, STABLE, 3.0, GT).state == "anomaly"
    assert monitor_anomaly.evaluate_anomaly(14.0, STABLE, 5.0, GT).state == "normal"


def test_too_little_history_is_its_own_state_and_never_alerts() -> None:
    result = monitor_anomaly.evaluate_anomaly(1e9, [10.0, 11.0], k=3.0, operator=GT)

    assert result.state == "insufficient_history"
    assert result.lower is None and result.upper is None


def test_no_history_is_insufficient() -> None:
    result = monitor_anomaly.evaluate_anomaly(5.0, [], k=3.0, operator=GT)

    assert result.state == "insufficient_history"


def test_non_finite_history_points_are_ignored() -> None:
    history = [10.0, float("nan"), 10.0, None, 10.0, float("inf")]

    result = monitor_anomaly.evaluate_anomaly(10.0, history, k=3.0, operator=GT)

    assert result.state == "normal"
    assert result.mean == pytest.approx(10.0)


def test_zero_variance_history_does_not_alert_on_the_same_value() -> None:
    # std is 0: the band must not collapse so that float noise or an equal
    # value reads as outside it.
    flat = [5.0] * 7

    assert monitor_anomaly.evaluate_anomaly(5.0, flat, 3.0, GT).state == "normal"
    assert monitor_anomaly.evaluate_anomaly(5.0, flat, 3.0, LT).state == "normal"
    assert (
        monitor_anomaly.evaluate_anomaly(5.0 + 1e-12, flat, 3.0, GT).state == "normal"
    )


def test_zero_variance_history_still_alerts_on_a_real_departure() -> None:
    flat = [5.0] * 7

    assert monitor_anomaly.evaluate_anomaly(9.0, flat, 3.0, GT).state == "anomaly"
    assert monitor_anomaly.evaluate_anomaly(1.0, flat, 3.0, LT).state == "anomaly"


def test_all_zero_history_with_a_new_value_alerts() -> None:
    zeros = [0.0] * 7

    assert monitor_anomaly.evaluate_anomaly(0.0, zeros, 3.0, GT).state == "normal"
    assert monitor_anomaly.evaluate_anomaly(4.0, zeros, 3.0, GT).state == "anomaly"


def test_full_periods_drops_the_partial_edge_buckets() -> None:
    hour = 3600
    start = datetime(2026, 8, 8, 0, 30, tzinfo=UTC)
    end = datetime(2026, 8, 8, 4, 30, tzinfo=UTC)
    rows = [
        {"timestamp": datetime(2026, 8, 8, h, tzinfo=UTC), "value": float(h)}
        for h in range(0, 5)
    ]

    values = monitor_anomaly.full_period_values(rows, start, end, hour)

    # 00:00 starts before the window and 04:00 ends after it.
    assert values == [1.0, 2.0, 3.0]


# --- Evaluation path ----------------------------------------------------------


def _monitor(**overrides) -> SimpleNamespace:
    fields = {
        "id": "monitor-1",
        "name": "Cost spike",
        "project": SimpleNamespace(name="Project"),
        "project_id": PROJECT_ID,
        "metric_type": MonitorMetricTypeChoices.DAILY_COST.value,
        "threshold_type": "anomaly_detection",
        "threshold_operator": GT,
        "critical_threshold_value": None,
        "warning_threshold_value": None,
        "alert_frequency": 60,
        "auto_threshold_time_window": 60,
        "threshold_rule": "current",
        "anomaly_std_multiplier": 3.0,
        "anomaly_history_periods": 7,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _history_rows(monitor, values) -> list[dict]:
    # ClickHouse buckets are aligned to the epoch (UTC midnight for a day),
    # not to the evaluation time: the last bucket ends at or before the
    # current window's start.
    period = monitor_mod.get_period_seconds(monitor)
    window_start = NOW - timedelta(seconds=period)
    ends = int(window_start.timestamp()) // period * period
    first = datetime.fromtimestamp(ends - period * len(values), tz=UTC)
    return [
        {"timestamp": first + timedelta(seconds=period * i), "value": v}
        for i, v in enumerate(values)
    ]


def _check(monitor, current, values):
    analytics = Mock()
    analytics.execute_ch_query.return_value = SimpleNamespace(
        data=_history_rows(monitor, values)
    )
    builder = Mock()
    builder.build_time_series_query.return_value = ("SELECT 1", {})
    with (
        patch.object(monitor_mod, "AnalyticsQueryService", return_value=analytics),
        patch.object(monitor_mod, "_handle_alert_trigger") as trigger,
    ):
        monitor_mod._check_thresholds_and_alert(
            monitor, current, NOW - timedelta(days=1), NOW, builder
        )
    return trigger, builder


def test_worker_alerts_critical_on_a_cost_spike() -> None:
    trigger, builder = _check(_monitor(), 90.0, STABLE)

    trigger.assert_called_once()
    assert str(trigger.call_args.args[2]) == "critical"
    assert "anomal" in trigger.call_args.args[1].lower()
    assert builder.build_time_series_query.call_args.args[0] == "daily_cost"


def test_worker_stays_quiet_inside_the_band() -> None:
    trigger, _ = _check(_monitor(), 10.5, STABLE)

    trigger.assert_not_called()


def test_worker_with_insufficient_history_does_not_alert_and_says_so() -> None:
    with patch.object(monitor_mod, "logger") as log:
        trigger, _ = _check(_monitor(), 1e9, [10.0])

    trigger.assert_not_called()
    assert any(
        call.args and call.args[0] == "monitor_anomaly_insufficient_history"
        for call in log.warning.call_args_list
    )


def test_worker_history_is_as_long_as_the_monitor_says() -> None:
    _, builder = _check(_monitor(anomaly_history_periods=14), 10.0, STABLE)

    start, end = builder.build_time_series_query.call_args.args[1:3]
    period = timedelta(seconds=monitor_mod.get_period_seconds(_monitor()))
    assert end - start == 14 * period


# --- Validation ---------------------------------------------------------------


def _validate(**data):
    base = {
        "threshold_type": "anomaly_detection",
        "threshold_operator": GT,
        "critical_threshold_value": None,
        "warning_threshold_value": None,
        "anomaly_std_multiplier": 3.0,
        "anomaly_history_periods": 7,
    }
    base.update(data)
    serializer = UserAlertMonitorSerializer.__new__(UserAlertMonitorSerializer)
    return serializer._validate_threshold_type(base)


def test_anomaly_monitor_validates_without_threshold_levels() -> None:
    _validate()


@pytest.mark.parametrize(
    "level", ["critical_threshold_value", "warning_threshold_value"]
)
def test_anomaly_monitor_rejects_threshold_levels(level) -> None:
    with pytest.raises(serializers.ValidationError):
        _validate(**{level: 5.0})


@pytest.mark.parametrize("k", [0, -1, 0.05, 51, float("nan")])
def test_anomaly_multiplier_out_of_range_is_rejected(k) -> None:
    with pytest.raises(serializers.ValidationError) as error:
        _validate(anomaly_std_multiplier=k)

    assert "anomaly_std_multiplier" in str(error.value.detail)


@pytest.mark.parametrize("periods", [0, 2, 91, -7])
def test_anomaly_history_out_of_range_is_rejected(periods) -> None:
    with pytest.raises(serializers.ValidationError) as error:
        _validate(anomaly_history_periods=periods)

    assert "anomaly_history_periods" in str(error.value.detail)


@pytest.mark.parametrize("k,periods", [(0.5, 3), (3, 7), (50, 90)])
def test_anomaly_settings_inside_the_range_are_accepted(k, periods) -> None:
    _validate(anomaly_std_multiplier=k, anomaly_history_periods=periods)


def test_static_still_requires_a_critical_threshold() -> None:
    with pytest.raises(serializers.ValidationError):
        _validate(threshold_type="static")


# --- Cost metric --------------------------------------------------------------

START = datetime(2026, 8, 7, tzinfo=UTC)
END = datetime(2026, 8, 8, tzinfo=UTC)


def _builder() -> MonitorMetricsQueryBuilder:
    return MonitorMetricsQueryBuilder(project_id=PROJECT_ID, filters=None)


def test_cost_value_query_sums_span_cost_and_is_null_without_cost() -> None:
    query, params = _builder().build_metric_value_query("daily_cost", START, END)

    assert "sum(cost)" in query
    assert "NULL" in query  # no cost data is no value, not a zero
    assert "start_time >= %(start_time)s" in query


def test_cost_series_query_sums_span_cost_per_bucket() -> None:
    query, _ = _builder().build_time_series_query("daily_cost", START, END, 86400)

    # A bucket with no priced span is no value (NULL), as in the value query.
    assert "sum(cost)" in query
    assert "countIf(cost != 0) = 0" in query
    assert "NULL" in query
    assert "GROUP BY timestamp" in query


def test_cost_historical_stats_is_the_per_period_total() -> None:
    query, params = _builder().build_historical_stats_query(
        "daily_cost", START, END, periods=7.0
    )

    assert "sum(cost)" in query
    assert params["baseline_periods"] == 7.0


def test_cost_period_is_one_day_and_its_baseline_is_a_per_period_total() -> None:
    monitor = _monitor()

    assert monitor_mod.get_period_seconds(monitor) == 24 * 60 * 60
    assert MonitorMetricTypeChoices.DAILY_COST in monitor_mod.PER_PERIOD_TOTAL_METRICS
    start = monitor_mod._get_metric_window_start(
        monitor, NOW - timedelta(minutes=60), NOW
    )
    assert start == NOW - timedelta(days=1)


@pytest.mark.parametrize("threshold_type", ["static", "percentage_change"])
def test_cost_metric_is_accepted_with_the_other_threshold_methods(
    threshold_type,
) -> None:
    _validate(
        threshold_type=threshold_type,
        critical_threshold_value=10.0,
        warning_threshold_value=5.0,
    )
    assert "daily_cost" in MonitorMetricTypeChoices.values
