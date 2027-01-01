"""Observe usage filter and usage-sorted trace list materialize trace_usage_metrics."""

import pytest

from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)

pytestmark = pytest.mark.unit

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
TRACE_ID = "00000000-0000-4000-8000-0000000000aa"


def _time_filter() -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-10-15T10:00:00Z", "2026-10-15T12:00:00Z"],
        },
    }


def _cost_filter() -> dict:
    return {
        "column_id": "cost",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "number",
            "filter_op": "greater_than_or_equal",
            "filter_value": 0.5,
        },
    }


def _assert_materialized_usage(sql: str) -> None:
    assert "AS trace_usage_metrics" in sql
    assert "ARRAY JOIN trace_usage_metrics AS usage_metrics" in sql
    assert "usage_metrics.2 AS usage_cost" in sql
    assert "usage_metrics.3 AS usage_total_tokens" in sql
    assert "usage_metrics.4 AS usage_prompt_tokens" in sql
    assert "usage_metrics.5 AS usage_completion_tokens" in sql
    assert "AS usage_spans" not in sql
    assert "AS repeated_usage_ids" not in sql
    assert "AS billable_usage_spans" not in sql
    assert "arraySum(s -> s.6, billable_usage_spans)" in sql
    assert "arraySum(s -> s.7, billable_usage_spans)" in sql
    assert "arraySum(s -> s.8, billable_usage_spans)" in sql


def test_observe_usage_filter_materializes_usage_metrics():
    builder = ObserveTraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), _cost_filter()],
    )
    sql, _ = builder.build_filter_match_query([TRACE_ID])
    _assert_materialized_usage(sql)


@pytest.mark.parametrize("kwargs", [{}, {"include_total": True}, {"count_only": True}])
def test_observe_usage_sorted_query_materializes_usage_metrics(kwargs):
    builder = ObserveTraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), _cost_filter()],
        page_number=0,
        page_size=10,
    )
    sql, _ = builder.build_usage_sorted_query(
        [{"column_id": "cost", "direction": "desc"}],
        **kwargs,
    )
    _assert_materialized_usage(sql)
    assert "start_time >= fromUnixTimestamp64Micro(%(usage_span_floor_us)s)" in sql
    assert "start_time < fromUnixTimestamp64Micro(%(usage_span_ceil_us)s)" in sql
