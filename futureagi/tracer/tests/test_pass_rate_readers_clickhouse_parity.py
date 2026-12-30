"""ClickHouse-backed parity tests for pass-rate graph, monitor, and hourly rollup readers.

Verifies against a real ClickHouse instance that all three PASS_FAIL readers agree on
the same window:
- Unresolved rows (``output_bool IS NULL``) are excluded from the denominator.
- A bucket/window with traffic but no verdict yields ``NULL`` (a gap / no data), not 0%.
- Monitor current value, historical stats, and time series agree with both the raw
  graph reader and the ``eval_metrics_hourly`` rollup reader.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from conftest import (
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.clickhouse.query_builders.eval_metrics import (
    PASS_FAIL,
    EvalMetricsQueryBuilder,
)
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.eval_metrics import (
    EvalMetricsQueryBuilderV2,
)
from tracer.tests._ch_seed import _ensure_ch_eval_logger_table
from tracer.tests.test_graph_native_cost_coverage import NativeAnalytics

pytestmark = pytest.mark.integration

START = datetime(2026, 10, 20, 12, tzinfo=UTC)
END = START + timedelta(hours=3)

_SPANS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS spans (
    id String,
    trace_id String,
    trace_session_id Nullable(UUID),
    project_id UUID,
    start_time DateTime64(3, 'UTC'),
    created_at DateTime64(3, 'UTC'),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
)
ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, start_time, id)
"""

# Same columns, engine and key as v2/schema/019_id_remap.sql. The eval monitor
# statements resolve session ids through it.
_SESSION_REMAP_DDL = """
CREATE TABLE IF NOT EXISTS trace_session_id_remap (
    old_id UUID,
    new_id UUID,
    version DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
)
ENGINE = ReplacingMergeTree(version)
ORDER BY old_id
"""

_EVAL_METRICS_HOURLY_DDL = """
CREATE TABLE IF NOT EXISTS eval_metrics_hourly (
    custom_eval_config_id Nullable(UUID),
    project_id UUID,
    hour DateTime('UTC'),
    eval_count SimpleAggregateFunction(sum, UInt64),
    float_sum SimpleAggregateFunction(sum, Float64),
    float_count SimpleAggregateFunction(sum, UInt64),
    bool_pass SimpleAggregateFunction(sum, UInt64),
    bool_fail SimpleAggregateFunction(sum, UInt64),
    error_count SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree()
ORDER BY (project_id, custom_eval_config_id, hour)
SETTINGS allow_nullable_key = 1
"""


@pytest.fixture
def ch_pass_rate_store(settings, custom_eval_config):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    with _ch_test_owned_database("test_pass_rate_parity_") as database:
        http = _open_ch_test_http_client(database=database)
        try:
            _ensure_ch_eval_logger_table(http)
            http.command(_SPANS_TABLE_DDL)
            http.command(_SESSION_REMAP_DDL)
            http.command(_EVAL_METRICS_HOURLY_DDL)

            def seed_bucket(
                verdicts: list[bool | None],
                *,
                hour: int = 0,
                seed_rollup: bool = True,
                error: bool = False,
                output_str: str | None = None,
                status: str = "completed",
            ) -> None:
                ts = START + timedelta(hours=hour, minutes=5)
                span_rows: list[list[Any]] = []
                eval_rows: list[list[Any]] = []
                for verdict in verdicts:
                    span_id = str(uuid.uuid4())
                    trace_id = str(uuid.uuid4())
                    span_rows.append(
                        [span_id, trace_id, custom_eval_config.project_id, ts, ts, 0]
                    )
                    eval_rows.append(
                        [
                            str(uuid.uuid4()),
                            span_id,
                            None,
                            "span",
                            str(custom_eval_config.id),
                            None if verdict is None else (1 if verdict else 0),
                            None,
                            output_str,
                            1 if error else 0,
                            None,
                            None,
                            "{}",
                            status,
                            None,
                            ts,
                            0,
                            1,
                        ]
                    )
                if span_rows:
                    http.insert(
                        "spans",
                        span_rows,
                        column_names=[
                            "id",
                            "trace_id",
                            "project_id",
                            "start_time",
                            "created_at",
                            "is_deleted",
                        ],
                    )
                    http.insert(
                        "tracer_eval_logger",
                        eval_rows,
                        column_names=[
                            "id",
                            "observation_span_id",
                            "trace_session_id",
                            "target_type",
                            "custom_eval_config_id",
                            "output_bool",
                            "output_float",
                            "output_str",
                            "error",
                            "error_message",
                            "eval_explanation",
                            "results_explanation",
                            "status",
                            "skipped_reason",
                            "created_at",
                            "deleted",
                            "_peerdb_version",
                        ],
                    )
                if seed_rollup and verdicts:
                    bucket_hour = START + timedelta(hours=hour)
                    bool_pass = sum(1 for v in verdicts if v is True)
                    bool_fail = sum(1 for v in verdicts if v is False)
                    error_count = len(verdicts) if error else 0
                    http.insert(
                        "eval_metrics_hourly",
                        [
                            [
                                custom_eval_config.id,
                                custom_eval_config.project_id,
                                bucket_hour,
                                len(verdicts),
                                0.0,
                                0,
                                bool_pass,
                                bool_fail,
                                error_count,
                            ]
                        ],
                        column_names=[
                            "custom_eval_config_id",
                            "project_id",
                            "hour",
                            "eval_count",
                            "float_sum",
                            "float_count",
                            "bool_pass",
                            "bool_fail",
                            "error_count",
                        ],
                    )

            with _ch_test_native_client(database=database) as native:
                yield seed_bucket, NativeAnalytics(native), native
        finally:
            http.close()


def _monitor(config, *, threshold_value: str = "Passed") -> MonitorMetricsQueryBuilder:
    return MonitorMetricsQueryBuilder(
        project_id=str(config.project_id),
        eval_config_id=str(config.id),
        eval_output_type="PASS_FAIL",
        threshold_metric_value=threshold_value,
    )


def _bucket_iso(hour: int) -> str:
    return (START + timedelta(hours=hour)).isoformat()


def test_monitor_current_value_excludes_null_verdicts_and_returns_null_on_no_verdict_window(
    ch_pass_rate_store, custom_eval_config
) -> None:
    seed_bucket, _, native = ch_pass_rate_store
    seed_bucket([True, True, True, False, None, None], hour=0)
    seed_bucket([None, None], hour=1)

    passed_monitor = _monitor(custom_eval_config, threshold_value="Passed")
    failed_monitor = _monitor(custom_eval_config, threshold_value="Failed")

    sql_h0, params_h0 = passed_monitor.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START,
        START + timedelta(hours=1),
    )
    assert native.execute(sql_h0, params_h0) == [(pytest.approx(0.75),)]

    sql_fail, params_fail = failed_monitor.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START,
        START + timedelta(hours=1),
    )
    assert native.execute(sql_fail, params_fail) == [(pytest.approx(0.25),)]

    sql_h1, params_h1 = passed_monitor.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START + timedelta(hours=1),
        START + timedelta(hours=2),
    )
    assert native.execute(sql_h1, params_h1) == [(None,)]

    sql_h2, params_h2 = passed_monitor.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START + timedelta(hours=2),
        START + timedelta(hours=3),
    )
    assert native.execute(sql_h2, params_h2) == [(None,)]


def test_monitor_historical_stats_exclude_null_verdicts_and_return_null_on_empty_verdicts(
    ch_pass_rate_store, custom_eval_config
) -> None:
    seed_bucket, _, native = ch_pass_rate_store
    seed_bucket([True, True, True, False, None, None], hour=0)
    seed_bucket([None, None], hour=1)

    monitor = _monitor(custom_eval_config)

    sql_h0, params_h0 = monitor.build_historical_stats_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START,
        START + timedelta(hours=1),
    )
    [(mean, stddev)] = native.execute(sql_h0, params_h0)
    assert mean == pytest.approx(0.75)
    assert stddev == pytest.approx(math.sqrt(0.75 * 0.25))

    sql_h1, params_h1 = monitor.build_historical_stats_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START + timedelta(hours=1),
        START + timedelta(hours=2),
    )
    assert native.execute(sql_h1, params_h1) == [(None, None)]


def test_monitor_time_series_excludes_null_verdicts_and_returns_gap_for_unverdicted_bucket(
    ch_pass_rate_store, custom_eval_config
) -> None:
    seed_bucket, _, native = ch_pass_rate_store
    seed_bucket([True, True, True, False, None, None], hour=0)
    seed_bucket([None, None], hour=1)

    monitor = _monitor(custom_eval_config)
    sql, params = monitor.build_time_series_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START,
        END,
        3600,
    )
    rows = native.execute(sql, params)
    by_bucket = {
        (
            ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
        ).isoformat(): val
        for ts, val in rows
    }
    assert by_bucket[_bucket_iso(0)] == pytest.approx(0.75)
    assert by_bucket.get(_bucket_iso(1)) is None
    assert _bucket_iso(2) not in by_bucket


def test_monitor_excludes_errored_and_unresolved_status_evals_with_verdict(
    ch_pass_rate_store, custom_eval_config
) -> None:
    seed_bucket, _, native = ch_pass_rate_store
    seed_bucket([True, True, True, False], hour=0, seed_rollup=False)
    seed_bucket(
        [False, False], hour=0, seed_rollup=False, error=True, output_str="ERROR"
    )
    seed_bucket([False], hour=0, seed_rollup=False, error=True)
    seed_bucket([False], hour=0, seed_rollup=False, output_str="ERROR")
    seed_bucket([False], hour=0, seed_rollup=False, status="pending")

    monitor = _monitor(custom_eval_config)
    sql, params = monitor.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        START,
        START + timedelta(hours=1),
    )
    assert native.execute(sql, params) == [(pytest.approx(0.75),)]


def test_hourly_rollup_mixed_verdicts_and_no_verdict_gap_not_zero(
    ch_pass_rate_store, custom_eval_config
) -> None:
    seed_bucket, analytics, _ = ch_pass_rate_store
    seed_bucket([True, True, True, False, None, None], hour=0)
    seed_bucket([None, None], hour=1)

    builder = EvalMetricsQueryBuilder(
        custom_eval_config_id=str(custom_eval_config.id),
        project_id=str(custom_eval_config.project_id),
        start_date=START,
        end_date=END - timedelta(minutes=1),
        interval="hour",
        eval_output_type=PASS_FAIL,
        eval_name=custom_eval_config.name,
        use_preaggregated=True,
    )
    query, params = builder.build()
    assert "FROM eval_metrics_hourly" in query

    result = analytics.execute_ch_query(query, params)
    assert len(result.data) == 2
    assert result.data[0]["value"] == pytest.approx(75.0)
    assert result.data[1]["value"] is None

    formatted = builder.format_result(result.data, result.columns)
    assert formatted["data"] == [
        {"timestamp": _bucket_iso(0), "value": 75.0},
        {"timestamp": _bucket_iso(1), "value": None},
        {"timestamp": _bucket_iso(2), "value": None},
    ]


def test_graph_monitor_and_rollup_agree_on_same_window(
    ch_pass_rate_store, custom_eval_config
) -> None:
    seed_bucket, analytics, native = ch_pass_rate_store
    seed_bucket([True, True, True, False, None, None], hour=0)
    seed_bucket([None, None], hour=1)

    window_end_inclusive = END - timedelta(minutes=1)

    raw_builder = EvalMetricsQueryBuilderV2(
        project_id=str(custom_eval_config.project_id),
        custom_eval_config_id=str(custom_eval_config.id),
        eval_name=custom_eval_config.name,
        start_date=START,
        end_date=window_end_inclusive,
        interval="hour",
        eval_output_type=PASS_FAIL,
    )
    raw_sql, raw_params = raw_builder.build()
    raw_res = analytics.execute_ch_query(raw_sql, raw_params)
    raw_series = raw_builder.format_result(raw_res.data, raw_res.columns)["data"]

    rollup_builder = EvalMetricsQueryBuilder(
        custom_eval_config_id=str(custom_eval_config.id),
        project_id=str(custom_eval_config.project_id),
        start_date=START,
        end_date=window_end_inclusive,
        interval="hour",
        eval_output_type=PASS_FAIL,
        eval_name=custom_eval_config.name,
        use_preaggregated=True,
    )
    rollup_sql, rollup_params = rollup_builder.build()
    rollup_res = analytics.execute_ch_query(rollup_sql, rollup_params)
    rollup_series = rollup_builder.format_result(rollup_res.data, rollup_res.columns)[
        "data"
    ]

    monitor = _monitor(custom_eval_config)
    series_sql, series_params = monitor.build_time_series_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END, 3600
    )
    monitor_series_map = {
        (
            ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
        ).isoformat(): (val * 100.0 if val is not None else None)
        for ts, val in native.execute(series_sql, series_params)
    }

    expected_by_hour = {0: 75.0, 1: None, 2: None}
    for hour, expected in expected_by_hour.items():
        bucket = _bucket_iso(hour)
        sql_val, params_val = monitor.build_metric_value_query(
            MonitorMetricTypeChoices.EVALUATION_METRICS,
            START + timedelta(hours=hour),
            START + timedelta(hours=hour + 1),
        )
        [(current_raw,)] = native.execute(sql_val, params_val)
        current_pct = current_raw * 100.0 if current_raw is not None else None

        assert raw_series[hour]["timestamp"] == bucket
        assert rollup_series[hour]["timestamp"] == bucket
        assert raw_series[hour]["value"] == expected
        assert rollup_series[hour]["value"] == expected
        assert current_pct == expected
        assert monitor_series_map.get(bucket) == expected
