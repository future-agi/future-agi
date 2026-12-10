"""Pass-rate readers must ignore rows without a pass/fail verdict.

Monitors and the hourly rollup must agree with the raw graph reader: rows with
a NULL ``output_bool`` are not failures, and a bucket with no verdict is a gap.
These are SQL-shape assertions and do not require ClickHouse.
"""

from __future__ import annotations

from datetime import UTC, datetime

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.clickhouse.query_builders.eval_metrics import (
    PASS_FAIL,
    EvalMetricsQueryBuilder,
)
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-2222-2222-222222222222"
START = datetime(2026, 8, 1, tzinfo=UTC)
END = datetime(2026, 8, 8, tzinfo=UTC)


def _monitor() -> MonitorMetricsQueryBuilder:
    return MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type="PASS_FAIL",
        threshold_metric_value="Passed",
    )


def _squash(sql: str) -> str:
    return " ".join(sql.split())


def test_monitor_current_value_counts_only_verdict_rows() -> None:
    sql, _ = _monitor().build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    assert (
        "avgIf( CASE WHEN output_bool = %(output_bool_val)s THEN 1.0 ELSE 0.0 END,"
        " output_bool IS NOT NULL )"
    ) in _squash(sql)


def test_monitor_historical_stats_filter_null_verdicts() -> None:
    sql, _ = _monitor().build_historical_stats_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    inner = sql.split("FROM (", 1)[1]
    assert "WHERE output_bool IS NOT NULL" in inner
    assert inner.index("monitor_eval_rows") < inner.index(
        "WHERE output_bool IS NOT NULL"
    )


def test_monitor_series_counts_only_verdict_rows() -> None:
    sql, _ = _monitor().build_time_series_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END, 3600
    )
    assert (
        "avgIf(CASE WHEN output_bool = %(output_bool_val)s "
        "THEN 1.0 ELSE 0.0 END, output_bool IS NOT NULL)"
    ) in sql


def test_rollup_no_verdict_bucket_is_null_not_zero() -> None:
    builder = EvalMetricsQueryBuilder(
        EVAL_CONFIG_ID, PROJECT_ID, START, END, "day", PASS_FAIL
    )
    query, _ = builder.build()
    assert "FROM eval_metrics_hourly" in query
    assert "nullIf(sum(bool_pass) + sum(bool_fail), 0)" in query
    assert "greatest(sum(bool_pass) + sum(bool_fail), 1)" not in query
