"""Monitor builder EVALUATION_METRICS query-shape regressions.

Eval reads collapse the latest physical version per id inside a bounded scan,
then apply live/error/status guards outside that collapse.  Span membership is
windowed, and the SQL still goes through the v2 rewrite so a spliced
span-attribute filter fragment is translated to v2 columns.  These are pure
SQL-string assertions and do not require ClickHouse.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.trajectdb.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.trajectdb.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-2222-2222-222222222222"
START = datetime(2026, 8, 1, tzinfo=UTC)
END = datetime(2026, 8, 8, tzinfo=UTC)

LEGACY_ND = "(deleted = 0 OR deleted IS NULL)"
ATTR_FILTER = {
    "span_attributes_filters": [
        {
            "column_id": "my.attr",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "x",
            },
        }
    ]
}


def _builder(
    cls: type[MonitorMetricsQueryBuilder] = MonitorMetricsQueryBuilder,
    output_type: str = "SCORE",
    filters=None,
) -> MonitorMetricsQueryBuilder:
    return cls(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type=output_type,
        filters=filters,
    )


def _eval_sqls(
    cls: type[MonitorMetricsQueryBuilder] = MonitorMetricsQueryBuilder,
    filters=None,
) -> list[str]:
    b = _builder(cls, filters=filters)
    return [
        b.build_metric_value_query(
            MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
        )[0],
        b.build_historical_stats_query(
            MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
        )[0],
        b.build_time_series_query(
            MonitorMetricTypeChoices.EVALUATION_METRICS, START, END, 3600
        )[0],
    ]


@pytest.mark.parametrize(
    "cls", [MonitorMetricsQueryBuilder, MonitorMetricsQueryBuilderV2]
)
def test_session_results_join_on_the_sessions_active_in_the_window(cls) -> None:
    # A session result names no span. It is read beside the span results, once
    # per active session (per series bucket), with ids resolved on both sides.
    for sql in _eval_sqls(cls):
        span_part, session_part = sql.split("UNION ALL", 1)
        assert "target_type" not in span_part
        assert session_part.count("target_type = 'session'") == 2
        assert "observation_span_id" not in session_part
        assert "FROM spans FINAL" in session_part
        assert "start_time < %(end_time)s" in session_part
        assert "latest_eval.evaluated_session_id = eval_session.any_id" in session_part
        assert "session_span.member_session_id = span_session.any_id" in session_part
        # The same completed-row guards as the span results.
        assert sql.count("latest_eval.error = 0") == 2
        assert sql.count("latest_eval.status NOT IN") == 2
    value_sql, stats_sql, ts_sql = _eval_sqls(cls)
    for sql in (value_sql, stats_sql):
        assert "GROUP BY session_key\n" in sql
    assert "GROUP BY session_key, span_start_time" in ts_sql


def _eval_guards(sql: str) -> str:
    # Eval-row conditions live in the WHERE after the membership join.
    return sql.split("ON eval_scan.observation_span_id = sp.id", 1)[1]


def test_eval_table_window_is_loose_lower_bound_only() -> None:
    # The eval row's own created_at gets only a skew-padded lower bound
    # (eval time >= span time >= window start): prunes the eval table
    # without dropping late-computed evals for in-window spans. No exact or
    # upper eval-time window — that measured "evals computed recently", not
    # "quality of recent activity" (8,577 vs 400 evals for the same hour).
    for sql in _eval_sqls():
        guards = _eval_guards(sql)
        assert "eval_scan.created_at >=" in guards
        assert "%(start_time)s - INTERVAL 1 DAY" in guards
        assert "eval_scan.created_at < %(end_time)s" not in guards
        assert "eval_scan.created_at BETWEEN" not in sql


def test_eval_rows_exclude_non_completed_statuses() -> None:
    # Pending/running/skipped/errored work items carry NULL outputs that
    # would read as failures (a burst of newly-enqueued evals must not
    # depress the pass rate). Mirrors span_list.py / filters.py.
    for sql in _eval_sqls():
        guards = _eval_guards(sql)
        assert "latest_eval.error = 0" in guards
        assert "ifNull(latest_eval.output_str, '') != 'ERROR'" in guards
        for status in ("pending", "running", "skipped", "errored"):
            assert status in guards
        assert "'completed'" not in guards  # NOT-IN keeps empty/NULL rows


@pytest.mark.parametrize("output_type", ["SCORE", "PASS_FAIL", "CHOICES"])
def test_all_eval_output_types_build(output_type: str) -> None:
    b = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type=output_type,
        threshold_metric_value="Passed" if output_type != "SCORE" else None,
    )
    sql, _ = b.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    assert "FROM " in sql and "custom_eval_config_id" in sql


def test_choices_without_threshold_value_returns_null() -> None:
    # A CHOICES monitor with no selected choice can't compute anything — all
    # three query families must return the NULL/no-data shape, not broken SQL.
    b = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type="CHOICES",
        threshold_metric_value=None,
    )
    value_sql, _ = b.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    stats_sql, _ = b.build_historical_stats_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    ts_sql, _ = b.build_time_series_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END, 3600
    )
    assert "NULL" in value_sql and "output_str_list" not in value_sql
    assert "NULL" in stats_sql and "output_str_list" not in stats_sql
    assert "output_str_list" not in ts_sql


