"""Monitor builder session metrics + monitor filters: trace_session_id column,
remap-resolved grouping, and the stable content-class filters (observation_type,
span_attributes_filters). Pure SQL-string assertions, no ClickHouse.

Entity/time-scoping filter keys (session_id/trace_id/span_id/date_range/
created_at) are intentionally not honored on monitors — a continuous alert owns
its own rolling window, so pinning it to momentary ids or an absolute range would
make the metric age out and the alert silently go dark."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.trajectdb.query_builders.why_events import to_ns

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
START = datetime(2026, 8, 1, tzinfo=timezone.utc)
END = datetime(2026, 8, 8, tzinfo=timezone.utc)


def _builder(
    filters: Optional[Dict[str, Any]] = None,
) -> MonitorMetricsQueryBuilder:
    return MonitorMetricsQueryBuilder(project_id=PROJECT_ID, filters=filters)


def _assert_session_ok(sql: str) -> None:
    assert "trace_session_id" in sql
    assert "session_id != ''" not in sql, "invalid String guard on a UUID column"
    # No bare session_id column ref (strip the trace_session_id token first).
    assert " session_id" not in sql.replace("trace_session_id", "")


@pytest.mark.parametrize("key", ["session_id", "trace_id", "span_id", "created_at"])
def test_entity_and_time_scoping_keys_are_ignored(key: str) -> None:
    # These keys don't make sense on a continuous alert and must not compile to
    # any predicate — no id match, no 1 = 0, no created_at bound.
    sql, params = _builder(filters={key: "irrelevant"}).build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
    )
    assert "mf_session_ids" not in sql
    assert "mf_trace_ids" not in sql
    assert "mf_span_ids" not in sql
    assert "mf_created_at" not in sql
    assert not any(k.startswith("mf_") for k in params)


def test_date_range_filter_is_ignored() -> None:
    # A stray absolute window (e.g. copied from a dashboard filter) is dropped,
    # not parsed — so it neither raises nor pins the rolling window.
    sql, params = _builder(
        filters={"date_range": ["not-a-date", "2026-08-01"]}
    ).build_metric_value_query(MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END)
    assert "mf_dr_start" not in sql
    assert not any(k.startswith("mf_") for k in params)


def test_non_list_non_str_observation_type_raises() -> None:
    # PG raised on bad observation_type values; silently dropping the filter
    # would broaden the metric instead.
    with pytest.raises(ValueError, match="observation_type"):
        _builder(filters={"observation_type": 123})


@pytest.mark.parametrize("key", ["session_id", "trace_id", "span_id"])
def test_empty_ignored_key_does_not_emit_always_false(key: str) -> None:
    # Removed keys are ignored, so even an empty selection must not inject a
    # 1 = 0 that would silently zero out the metric.
    sql, _ = _builder(filters={key: []}).build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
    )
    assert "1 = 0" not in sql


# --- span-attribute filter span scoping -------------------------------------

ATTR_FILTER = {
    "span_attributes_filters": [
        {
            "column_id": "llm.model_name",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "gpt-4o",
            },
        }
    ]
}


@pytest.mark.parametrize("family", ["value", "historical", "time_series"])
def test_attr_filter_start_date_bound_in_all_families(family: str) -> None:
    # Every build method keeps its spans inside the window beside the filter.
    b = _builder(filters=ATTR_FILTER)
    if family == "value":
        sql, params = b.build_metric_value_query(
            MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
        )
    elif family == "historical":
        sql, params = b.build_historical_stats_query(
            MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
        )
    else:
        sql, params = b.build_time_series_query(
            MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END, 3600
        )
    assert (params["start_ns"], params["end_ns"]) == (to_ns(START), to_ns(END))
    assert "start_ns >= {start_ns:Int64} AND start_ns < {end_ns:Int64}" in sql
    assert "gpt-4o" in params.values() and "gpt-4o" not in sql


# --- TH-11542: typed metadata.<key> span-attribute filters ------------------

TYPED_METADATA_FILTERS = {
    "span_attributes_filters": [
        {
            "column_id": "metadata.retry_count",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "number",
                "filter_op": "greater_than",
                "filter_value": 2,
            },
        },
        {
            "column_id": "metadata.vip",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "boolean",
                "filter_op": "equals",
                "filter_value": True,
            },
        },
    ]
}


def _validated_typed_metadata_filters() -> dict[str, Any]:
    from tracer.serializers.monitor import UserAlertMonitorSerializer

    validated = UserAlertMonitorSerializer().validate_filters(
        copy.deepcopy(TYPED_METADATA_FILTERS)
    )
    assert [f["column_id"] for f in validated["span_attributes_filters"]] == [
        "metadata.retry_count",
        "metadata.vip",
    ]
    return validated


