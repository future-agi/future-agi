"""Monitor builder session metrics + monitor filters: trace_session_id column,
remap-resolved grouping, and the stable content-class filters (observation_type,
span_attributes_filters). Pure SQL-string assertions, no ClickHouse.

Entity/time-scoping filter keys (session_id/trace_id/span_id/date_range/
created_at) are intentionally not honored on monitors — a continuous alert owns
its own rolling window, so pinning it to momentary ids or an absolute range would
make the metric age out and the alert silently go dark."""

from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from unittest import mock

import pytest
from clickhouse_connect.driver.binding import finalize_query

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.clickhouse.query_builders import monitor_metrics as mm
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)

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


def test_session_rates_value_resolves_remap() -> None:
    sql, _ = _builder().build_metric_value_query(
        MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES, START, END
    )
    _assert_session_ok(sql)
    assert "trace_session_id_remap" in sql, "missing session id remap resolution"


def test_session_rates_historical_resolves_remap() -> None:
    sql, _ = _builder().build_historical_stats_query(
        MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES, START, END
    )
    _assert_session_ok(sql)
    assert "trace_session_id_remap" in sql


def test_session_rates_time_series_resolves_remap() -> None:
    sql, _ = _builder().build_time_series_query(
        MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES, START, END, 3600
    )
    _assert_session_ok(sql)
    assert "trace_session_id_remap" in sql
    assert "GROUP BY timestamp, " in sql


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


def test_ignored_keys_are_logged() -> None:
    # Each dropped legacy key emits one observability log line; SQL unchanged.
    with mock.patch.object(mm, "logger") as mock_logger:
        sql, params = _builder(
            filters={"session_id": "x", "date_range": ["2026-08-01", "2026-08-08"]}
        ).build_metric_value_query(MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END)
    mock_logger.info.assert_any_call("monitor_filter_key_ignored", key="session_id")
    mock_logger.info.assert_any_call("monitor_filter_key_ignored", key="date_range")
    assert mock_logger.info.call_count == 2
    assert "1 = 0" not in sql
    assert not any(k.startswith("mf_") for k in params)


def test_handled_and_project_id_keys_do_not_log() -> None:
    with mock.patch.object(mm, "logger") as mock_logger:
        _builder(
            filters={"observation_type": ["llm"], "project_id": PROJECT_ID}
        ).build_metric_value_query(MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END)
    mock_logger.info.assert_not_called()


def test_empty_observation_type_list_is_always_false() -> None:
    sql, _ = _builder(filters={"observation_type": []}).build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
    )
    assert "1 = 0" in sql
    assert "IN %(mf_obs_type)s" not in sql


def test_non_list_non_str_observation_type_raises() -> None:
    # PG raised on bad observation_type values; silently dropping the filter
    # would broaden the metric instead.
    with pytest.raises(ValueError, match="observation_type"):
        _builder(filters={"observation_type": 123})


def test_span_attr_filter_is_inline_span_scoped() -> None:
    filters = {
        "span_attributes_filters": [
            {
                "column_id": "session.id",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "x",
                },
            }
        ]
    }
    b = _builder(filters=filters)
    assert b._filter_clause, "attr filter must compile to a non-empty clause"
    # Span mode (PG parity): a direct predicate on the span row, no
    # trace-membership subquery.
    assert "session.id" in b._filter_params.values()
    assert "mapContains(span_attr_str, 'session.id')" not in b._filter_clause
    assert "mapContains(span_attr_str, 'session.id')" in finalize_query(
        b._filter_clause, b._filter_params
    )
    assert "trace_id IN (" not in b._filter_clause
    sql, params = b.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
    )
    # Predicate rides the tenant-scoped outer scan; no unscoped subquery.
    assert "WHERE 1 = 1" not in sql
    assert "trace_id IN (" not in sql
    assert "session.id" in params.values()
    assert "mapContains(span_attr_str, 'session.id')" in finalize_query(sql, params)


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


def test_attr_filter_compiles_to_inline_predicate() -> None:
    # Span mode: the filter is a direct predicate on the (window-pruned)
    # outer scan — no trace-membership subquery, so no scan of the
    # project's entire span history.
    b = _builder(filters=ATTR_FILTER)
    assert "llm.model_name" in b._filter_params.values()
    assert "mapContains(span_attr_str, 'llm.model_name')" not in b._filter_clause
    rendered = finalize_query(b._filter_clause, b._filter_params)
    assert "mapContains(span_attr_str, 'llm.model_name')" in rendered
    assert "span_attr_str['llm.model_name']" in rendered
    assert "trace_id IN (" not in b._filter_clause


@pytest.mark.parametrize("family", ["value", "historical", "time_series"])
def test_attr_filter_start_date_bound_in_all_families(family: str) -> None:
    # Every build method still binds %(start_date)s for the date-scoped
    # subqueries other filter types (scores/evals/end-user) can emit.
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
    assert params["start_date"] == params["start_time"]


def test_attr_filter_inlined_into_eval_span_subquery() -> None:
    # Eval monitors splice the same inline predicate into their span
    # membership subquery — still span-scoped, no trace-membership hop.
    b = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        filters=ATTR_FILTER,
        eval_config_id="22222222-2222-2222-2222-222222222222",
        eval_output_type="SCORE",
    )
    sql, params = b.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS, START, END
    )
    assert "llm.model_name" in params.values()
    rendered = finalize_query(sql, params)
    assert "mapContains(span_attr_str, 'llm.model_name')" in rendered
    assert "trace_id IN (" not in sql
    # The predicate lands inside the bounded spans subquery.
    spans_subq = rendered.split("FROM spans", 1)[1]
    assert "mapContains(span_attr_str, 'llm.model_name')" in spans_subq
    assert params["start_date"] == params["start_time"]


def test_dashboard_default_stays_unscoped() -> None:
    # The shared builder must stay byte-identical for callers that don't opt
    # in (dashboards): no %(start_date)s fragment in membership subqueries.
    from tracer.services.clickhouse.query_builders.filters import (
        ClickHouseFilterBuilder,
    )

    fb = ClickHouseFilterBuilder(table="spans", project_id=PROJECT_ID)
    clause, _ = fb.translate(ATTR_FILTER["span_attributes_filters"])
    assert "%(start_date)s" not in clause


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


def test_typed_metadata_filters_validate_and_compile_to_typed_maps() -> None:
    # Ingest derives metadata.<key> into span_attr_num / span_attr_bool; a
    # monitor on a normal metric must accept those filters and compile them
    # to the typed map predicates with the dotted key bound, not inlined.
    validated = _validated_typed_metadata_filters()
    b = _builder(filters=validated)
    assert {"metadata.retry_count", "metadata.vip"} <= set(b._filter_params.values())
    assert "'metadata.retry_count'" not in b._filter_clause
    assert "'metadata.vip'" not in b._filter_clause
    sql, params = b.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
    )
    rendered = finalize_query(sql, params)
    assert "mapContains(span_attr_num, 'metadata.retry_count')" in rendered
    assert re.search(r"span_attr_num\['metadata\.retry_count'\] > 2(\.0)?\b", rendered)
    assert "mapContains(span_attr_bool, 'metadata.vip')" in rendered
    assert "span_attr_bool['metadata.vip'] = 1" in rendered
    assert "span_attr_str['metadata." not in rendered


def test_typed_metadata_filters_compile_to_v2_typed_maps() -> None:
    # The v2 (CH 25.3) monitor builder: the same filters must
    # land on attrs_number / attrs_bool (the CH 25.3 typed maps ingest writes
    # the derived metadata.<key> into), with the dotted key still bound.
    b = MonitorMetricsQueryBuilderV2(
        project_id=PROJECT_ID, filters=_validated_typed_metadata_filters()
    )
    sql, params = b.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END
    )
    bound = list(params.values())
    assert "metadata.retry_count" in bound
    assert "metadata.vip" in bound
    assert "'metadata.retry_count'" not in sql
    assert "'metadata.vip'" not in sql
    assert "span_attr_" not in sql, "v1 map token survived the v2 rewrite"
    rendered = finalize_query(sql, params)
    assert "mapContains(attrs_number, 'metadata.retry_count')" in rendered
    assert re.search(r"attrs_number\['metadata\.retry_count'\] > 2(\.0)?\b", rendered)
    assert "mapContains(attrs_bool, 'metadata.vip')" in rendered
    assert "attrs_bool['metadata.vip'] = 1" in rendered
    assert "attrs_string['metadata." not in rendered
