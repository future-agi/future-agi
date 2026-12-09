"""Anomaly monitors: an aligned baseline, a meaningful floor, missing-not-zero
cost and tokens, a visible last state, and database defaults.

Pure Python plus a few database reads: no ClickHouse.
"""

from __future__ import annotations

import statistics
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from rest_framework import serializers

from tracer.models.monitor import UserAlertMonitor
from tracer.serializers.monitor import (
    UserAlertMonitorDetailSerializer,
    UserAlertMonitorSerializer,
    UserAlertMonitorThresholdPreviewResultSerializer,
)
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.utils import monitor as monitor_mod
from tracer.utils import monitor_anomaly
from tracer.utils.monitor_preview import get_threshold_preview

GT = "greater_than"
PROJECT_ID = "11111111-1111-1111-1111-111111111111"
# Not on an hour or a day boundary.
NOW = datetime(2026, 8, 8, 12, 7, 31, tzinfo=UTC)
MIGRATION = ("tracer", "0150_monitor_anomaly_detection_and_daily_cost")


def _monitor(**overrides) -> SimpleNamespace:
    fields = {
        "id": "monitor-1",
        "name": "Latency spike",
        "project": SimpleNamespace(name="Project"),
        "project_id": PROJECT_ID,
        "metric_type": "span_response_time",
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


def _epoch_buckets(start, end, period, value):
    """One row per epoch-aligned bucket that overlaps [start, end), as the
    series query returns them (a partial first or last bucket included)."""
    first = int(start.timestamp()) // period * period
    rows, at = [], first
    while at < end.timestamp():
        rows.append(
            {"timestamp": datetime.fromtimestamp(at, tz=UTC), "value": value(at)}
        )
        at += period
    return rows


def _run(monitor, current, values=None, *, serve=None):
    """Evaluate ``monitor``. The series read answers from ``serve(start, end)``
    (rows) or, by default, a flat ``values`` list laid on the last buckets the
    asked window holds. Returns (trigger, builder, state)."""
    builder = Mock()
    builder.build_time_series_query.return_value = ("SELECT 1", {})
    asked = {}

    def execute(query, params, **kwargs):
        start, end = builder.build_time_series_query.call_args.args[1:3]
        asked["window"] = (start, end)
        if serve is not None:
            return SimpleNamespace(data=serve(start, end))
        period = monitor_mod.get_period_seconds(monitor)
        rows = _epoch_buckets(start, end, period, lambda _at: None)
        for row, value in zip(reversed(rows), reversed(values or []), strict=False):
            row["value"] = value
        return SimpleNamespace(data=rows)

    analytics = Mock()
    analytics.execute_ch_query.side_effect = execute
    with (
        patch.object(monitor_mod, "AnalyticsQueryService", return_value=analytics),
        patch.object(monitor_mod, "_handle_alert_trigger") as trigger,
        patch.object(monitor_mod, "_record_anomaly_state") as record,
    ):
        monitor_mod._check_thresholds_and_alert(
            monitor, current, NOW - timedelta(days=1), NOW, builder
        )
    return trigger, builder, record


# --- Alignment ---------------------------------------------------------------


def test_the_window_asked_for_is_aligned_to_the_period() -> None:
    monitor = _monitor(anomaly_history_periods=3)
    _, builder, _ = _run(monitor, 90.0, [10.0, 11.0, 9.0])

    start, end = builder.build_time_series_query.call_args.args[1:3]
    period = 3600
    assert int(start.timestamp()) % period == 0
    assert int(end.timestamp()) % period == 0
    assert end - start == timedelta(seconds=3 * period)
    # The baseline never reaches into the period being judged.
    assert end <= NOW - timedelta(seconds=period)


def test_three_periods_make_three_buckets_when_now_is_off_the_boundary() -> None:
    monitor = _monitor(anomaly_history_periods=3)

    trigger, _, record = _run(
        monitor,
        90.0,
        serve=lambda start, end: _epoch_buckets(
            start, end, 3600, lambda at: [10.0, 11.0, 9.0][at // 3600 % 3]
        ),
    )

    trigger.assert_called_once()
    assert str(trigger.call_args.args[2]) == "critical"
    assert record.call_args.args[1] == "anomaly"


def test_the_default_seven_periods_use_seven_buckets() -> None:
    seen = {}

    def serve(start, end):
        rows = _epoch_buckets(start, end, 3600, lambda _at: 10.0)
        seen["rows"] = len(rows)
        return rows

    _run(_monitor(), 10.0, serve=serve)

    assert seen["rows"] == 7


def test_a_daily_monitor_asks_for_whole_utc_days() -> None:
    monitor = _monitor(metric_type="daily_cost", anomaly_history_periods=3)

    _, builder, _ = _run(monitor, 1.0, [1.0, 1.0, 1.0])

    start, end = builder.build_time_series_query.call_args.args[1:3]
    assert (start.hour, start.minute, start.second) == (0, 0, 0)
    assert (end.hour, end.minute, end.second) == (0, 0, 0)
    assert end - start == timedelta(days=3)


# --- Floor and sample std ---------------------------------------------------


def test_a_flat_zero_count_history_does_not_alert_on_one_error() -> None:
    monitor = _monitor(metric_type="count_of_errors")

    trigger, _, record = _run(monitor, 1.0, [0.0] * 6)

    trigger.assert_not_called()
    assert record.call_args.args[1] == "normal"


def test_a_big_jump_from_a_flat_zero_count_history_still_alerts() -> None:
    trigger, _, _ = _run(_monitor(metric_type="count_of_errors"), 50.0, [0.0] * 6)

    trigger.assert_called_once()


def test_a_flat_history_does_not_alert_on_a_tiny_change() -> None:
    trigger, _, _ = _run(_monitor(), 100.001, [100.0] * 6)

    trigger.assert_not_called()


def test_a_large_spike_over_a_flat_history_alerts() -> None:
    trigger, _, _ = _run(_monitor(), 150.0, [100.0] * 6)

    trigger.assert_called_once()


def test_the_band_is_never_narrower_than_five_percent_of_the_mean() -> None:
    result = monitor_anomaly.evaluate_anomaly(0.0, [100.0] * 6, 2.0, GT)

    assert result.upper - result.mean == pytest.approx(2.0 * 5.0)


def test_the_floor_is_one_for_counts_and_nothing_for_other_metrics() -> None:
    assert monitor_anomaly.metric_floor("count_of_errors") == 1.0
    assert monitor_anomaly.metric_floor("span_response_time") == 0.0
    assert monitor_anomaly.metric_floor("daily_cost") == 0.0


def test_a_metric_floor_widens_a_zero_band() -> None:
    result = monitor_anomaly.evaluate_anomaly(2.0, [0.0] * 6, 3.0, GT, metric_floor=1.0)

    assert (result.state, result.upper) == ("normal", pytest.approx(3.0))


def test_the_standard_deviation_is_the_sample_one() -> None:
    history = [8.0, 10.0, 12.0]

    result = monitor_anomaly.evaluate_anomaly(10.0, history, 3.0, GT)

    assert result.std == pytest.approx(statistics.stdev(history))
    assert result.std == pytest.approx(2.0)


# --- Missing is missing, not zero -------------------------------------------


def test_the_cost_series_query_is_null_for_a_bucket_with_no_priced_span() -> None:
    query, _ = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID, filters=None
    ).build_time_series_query(
        "daily_cost",
        datetime(2026, 8, 1, tzinfo=UTC),
        datetime(2026, 8, 8, tzinfo=UTC),
        86400,
    )

    assert "countIf(cost != 0) = 0" in query
    assert "THEN NULL" in query or "NULL," in query
    assert "sum(cost)" in query


@pytest.mark.parametrize("metric", ["daily_tokens_spent", "token_usage"])
def test_the_token_series_query_is_null_for_a_bucket_with_no_tokens(metric) -> None:
    query, _ = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID, filters=None
    ).build_time_series_query(
        metric,
        datetime(2026, 8, 1, tzinfo=UTC),
        datetime(2026, 8, 8, tzinfo=UTC),
        86400,
    )

    assert "nullIf(sum(total_tokens), 0)" in query


def test_unpriced_days_are_missing_history_not_a_zero_baseline() -> None:
    monitor = _monitor(metric_type="daily_cost")

    # Unpriced for six days (NULL), then pricing lands: $0.02 today.
    trigger, _, record = _run(monitor, 0.02, [None] * 6)

    trigger.assert_not_called()
    assert record.call_args.args[1] == "insufficient_history"


def test_priced_days_after_unpriced_ones_make_a_baseline_from_the_priced_ones() -> None:
    monitor = _monitor(metric_type="daily_cost")

    trigger, _, record = _run(monitor, 40.0, [None, None, None, 10.0, 11.0, 9.0, 10.0])

    trigger.assert_called_once()
    assert record.call_args.args[1] == "anomaly"


# --- History cap ------------------------------------------------------------


def _validate(**data):
    base = {
        "threshold_type": "anomaly_detection",
        "threshold_operator": GT,
        "critical_threshold_value": None,
        "warning_threshold_value": None,
        "anomaly_std_multiplier": 3.0,
        "anomaly_history_periods": 7,
        "metric_type": "span_response_time",
        "alert_frequency": 60,
    }
    base.update(data)
    serializer = UserAlertMonitorSerializer.__new__(UserAlertMonitorSerializer)
    return serializer._validate_threshold_type(base)


def test_total_history_is_capped_at_ninety_days() -> None:
    assert monitor_anomaly.MAX_HISTORY_DAYS == 90
    assert monitor_anomaly.max_history_periods(30 * 24 * 3600) == 3
    assert monitor_anomaly.max_history_periods(24 * 3600) == 90
    assert monitor_anomaly.max_history_periods(3600) == 90


def test_a_monthly_metric_may_keep_three_periods_and_no_more() -> None:
    _validate(metric_type="monthly_tokens_spent", anomaly_history_periods=3)
    with pytest.raises(serializers.ValidationError) as error:
        _validate(metric_type="monthly_tokens_spent", anomaly_history_periods=4)

    assert "anomaly_history_periods" in str(error.value.detail)
    assert "90 days" in str(error.value.detail)


def test_a_slow_frequency_caps_the_periods_by_the_days_they_span() -> None:
    # Weekly checks: 13 periods are 91 days.
    _validate(alert_frequency=7 * 24 * 60, anomaly_history_periods=12)
    with pytest.raises(serializers.ValidationError):
        _validate(alert_frequency=7 * 24 * 60, anomaly_history_periods=13)


def test_the_worker_never_scans_more_than_ninety_days() -> None:
    monitor = _monitor(metric_type="monthly_tokens_spent", anomaly_history_periods=7)

    _, builder, _ = _run(monitor, 5.0, [1.0, 1.0, 1.0])

    start, end = builder.build_time_series_query.call_args.args[1:3]
    assert end - start <= timedelta(days=90)


# --- Preview ----------------------------------------------------------------


def test_the_preview_says_anomaly_is_not_supported_instead_of_zero_fires() -> None:
    with patch("tracer.utils.monitor_preview.AnalyticsQueryService") as analytics:
        result = get_threshold_preview(_monitor(), now=NOW)

    analytics.assert_not_called()
    assert result["reason"] == "anomaly_not_supported"
    assert result["fire_count"] == 0
    assert result["series"] == []


def test_the_preview_contract_lists_the_anomaly_reason() -> None:
    field = UserAlertMonitorThresholdPreviewResultSerializer().fields["reason"]

    assert "anomaly_not_supported" in field.choices


# --- Visible last evaluation ------------------------------------------------


def test_each_evaluation_records_its_state() -> None:
    for values, current, state in [
        ([10.0, 11.0, 9.0, 10.0], 10.0, "normal"),
        ([10.0, 11.0, 9.0, 10.0], 99.0, "anomaly"),
        ([10.0], 99.0, "insufficient_history"),
    ]:
        _, _, record = _run(_monitor(), current, values)

        assert record.call_count == 1
        assert record.call_args.args[1] == state


@pytest.mark.django_db
def test_the_state_is_stored_on_the_monitor(organization, workspace, observe_project):
    monitor = UserAlertMonitor.objects.create(
        organization=organization,
        workspace=workspace,
        project=observe_project,
        name="Latency",
        metric_type="span_response_time",
        threshold_type="anomaly_detection",
        threshold_operator=GT,
        alert_frequency=60,
    )
    assert (monitor.last_evaluation_state, monitor.last_evaluation_at) == ("", None)

    monitor_mod._record_anomaly_state(monitor, "insufficient_history", NOW)

    stored = UserAlertMonitor._base_manager.get(pk=monitor.pk)
    assert stored.last_evaluation_state == "insufficient_history"
    assert stored.last_evaluation_at == NOW


def test_the_state_fields_are_read_only_and_in_the_detail() -> None:
    assert "last_evaluation_state" in UserAlertMonitorSerializer.Meta.read_only_fields
    assert "last_evaluation_at" in UserAlertMonitorSerializer.Meta.read_only_fields
    detail = UserAlertMonitorDetailSerializer().fields
    assert "last_evaluation_state" in detail
    assert "last_evaluation_at" in detail


# --- Database defaults -------------------------------------------------------

NEW_FIELDS = {
    "anomaly_std_multiplier": (3.0, "3"),
    "anomaly_history_periods": (7, "7"),
}


@pytest.mark.parametrize("name", sorted(NEW_FIELDS))
def test_the_model_keeps_a_database_default_for_each_new_number(name) -> None:
    field = UserAlertMonitor._meta.get_field(name)

    assert field.db_default == NEW_FIELDS[name][0]
    assert field.default == NEW_FIELDS[name][0]


def test_the_state_fields_have_database_defaults() -> None:
    state = UserAlertMonitor._meta.get_field("last_evaluation_state")
    at = UserAlertMonitor._meta.get_field("last_evaluation_at")

    assert state.db_default == ""
    assert at.null is True


@pytest.mark.django_db
def test_the_migration_sets_the_database_defaults() -> None:
    loader = MigrationLoader(connection)
    migration = loader.graph.nodes[MIGRATION]
    fields = {
        op.name: op.field
        for op in migration.operations
        if getattr(op, "model_name", "") == "useralertmonitor" and hasattr(op, "field")
    }
    for name, (value, _) in NEW_FIELDS.items():
        assert fields[name].db_default == value
    assert fields["last_evaluation_state"].db_default == ""

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name, column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'tracer_useralertmonitor' "
            "AND column_name IN ('anomaly_std_multiplier', "
            "'anomaly_history_periods', 'last_evaluation_state')"
        )
        defaults = dict(cursor.fetchall())
    assert set(defaults) == {
        "anomaly_std_multiplier",
        "anomaly_history_periods",
        "last_evaluation_state",
    }
    assert all(value is not None for value in defaults.values())
