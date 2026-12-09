"""SQL-string tests: exact_graph_reads / graph_dispatch eval readers route
through the eval-quality projection (late-span evals are NOT ASSESSED).

No database and no ClickHouse: queries are built and inspected as strings.
"""

from datetime import UTC, datetime
from unittest import mock

import pytest
from django.test import override_settings

from tracer.services.clickhouse import exact_graph_reads as egr
from tracer.services.clickhouse import graph_dispatch as gd
from tracer.services.clickhouse.bounded_graph_reads import GraphCandidateSample

LEGACY = "tracer_eval_logger"
V2 = "tracer_eval_logger_v2"
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 2, tzinfo=UTC)


def _assert_projection(sql, params):
    assert "late_skip_reason" in sql
    assert "FROM spans FINAL" in sql
    assert "late_span.is_deleted = 0" in sql
    assert params["late_skip_reason"]
    assert "late_key" in params


def test_candidates_exclude_not_assessed_and_bound_window():
    with override_settings(CH25_EVAL_LOGGER_TABLE=LEGACY):
        sql, params = egr._eval_partition_trace_ids_sql()
    _assert_projection(sql, params)
    assert "NOT ifNull((candidate_eval.target_type = 'span'" in sql
    # lookup bounded by the same eval rows (config + window), not project-wide
    window = sql.split("(toString(trace_id), id) IN (")[1]
    assert "candidate_eval.custom_eval_config_id" in window
    assert "candidate_eval.created_at >= %(start_date)s" in window
    assert "project_id = toUUID(%(project_id)s)" in sql
    assert "toUUID(%(eval_config_id)s)" in sql


V2_SOURCE = (
    "(SELECT *, 'completed' AS status, "
    "CAST(NULL AS Nullable(String)) AS skipped_reason "
    "FROM tracer_eval_logger_v2 FINAL)"
)


def test_candidates_keep_working_on_v2_logger():
    # v2 has no lifecycle columns: they are synthesized (late-span branch
    # applies, skip branch inert), never a failed read.
    with override_settings(CH25_EVAL_LOGGER_TABLE=V2):
        sql, params = egr._eval_partition_trace_ids_sql()
    _assert_projection(sql, params)
    assert f"FROM {V2_SOURCE} AS candidate_eval" in sql
    window = sql.split("(toString(trace_id), id) IN (")[1]
    assert f"FROM {V2_SOURCE} AS candidate_eval" in window
    assert "project_id = toUUID(%(project_id)s)" in sql


def _user_source(table):
    with (
        override_settings(CH25_EVAL_LOGGER_TABLE=table),
        mock.patch.object(egr, "_owned_user_eval_config_ids", return_value=("cfg-1",)),
    ):
        return egr._user_aggregate_source_sql(
            project_id="00000000-0000-0000-0000-0000000000aa",
            filters=[
                {
                    "column_id": "bool_eval_pass_rate",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 1,
                    },
                }
            ],
            start_date=START,
            end_date=END,
            include_trace_ids=False,
            candidate_trace_ids_param="cand",
        )


def test_user_eval_pass_rate_and_avg_exclude_not_assessed():
    sql, params, needs_eval = _user_source(LEGACY)
    assert needs_eval
    _assert_projection(sql, params)
    assert "countIf(eval_scan.output_bool = 1 AND (NOT ifNull(" in sql
    assert "avgIf(eval_scan.output_float, (NOT ifNull(" in sql
    # window bounded by the scored eval rows: owned configs + user traces
    window = sql.split("(toString(trace_id), id) IN (")[1]
    assert "eval_scan.custom_eval_config_id IN %(user_eval_config_ids)s" in window
    assert "user_span_metrics" in window
    # scoping retained
    assert params["user_eval_config_ids"] == ("cfg-1",)
    assert params["project_id"] == "00000000-0000-0000-0000-0000000000aa"


def test_user_eval_keeps_working_on_v2_logger():
    sql, params, needs_eval = _user_source(V2)
    assert needs_eval
    _assert_projection(sql, params)
    assert f"FROM {V2_SOURCE} AS eval_scan" in sql
    assert "avgIf(eval_scan.output_float, (NOT ifNull(" in sql


def test_user_eval_metrics_count_not_assessed_and_never_nan():
    sql, _params, _ = _user_source(LEGACY)
    cte = sql.split("user_eval_metrics AS (", 1)[1].split("GROUP BY ut.end_user_id", 1)[
        0
    ]
    # distinct omitted (target, config) pairs, as in the Python projection
    assert "uniqExactIf(" in cte
    assert "toString(eval_scan.custom_eval_config_id)" in cte
    assert "AS not_assessed_count" in cte
    # an all-late user has no score (NaN never escapes as a value)
    assert "ifNotFinite(avgIf(eval_scan.output_float" in cte
    assert cte.count("ifNotFinite(") == 2
    # carried to the user row; an all-late user reads NULL, not a zero
    assert "ifNull(ue.not_assessed_count, 0) AS not_assessed_count" in sql
    assert (
        "if(isNull(ue.avg_output_float) AND ifNull(ue.not_assessed_count, 0) > 0, "
        "NULL, coalesce(ue.avg_output_float, 0)) AS avg_output_float"
    ) in sql


class _Analytics:
    def __init__(self):
        self.calls = []

    def execute_ch_query(self, query, params, **kwargs):
        self.calls.append((query, params))
        return mock.Mock(data=[])


def _sample(rows):
    return GraphCandidateSample(
        rows=tuple(rows),
        query_complete=True,
        query_status="complete",
        query_error_code=None,
        window_start=START,
        window_end=END,
        elapsed_ms=0.0,
        query_count=1,
        rows_returned=len(rows),
        result_payload_bytes=0,
        total_rows_lower_bound=len(rows),
    )


def _run_rows(observe_type, rows):
    analytics = _Analytics()
    with override_settings(CH25_EVAL_LOGGER_TABLE=LEGACY):
        gd._finite_eval_rows(
            analytics=analytics,
            sample=_sample(rows),
            observe_type=observe_type,
            eval_config_id="11111111-1111-1111-1111-111111111111",
            project_id="22222222-2222-2222-2222-222222222222",
            started=gd.monotonic(),
        )
    return analytics.calls[0]


@pytest.mark.parametrize(
    "observe_type,rows,scope_param",
    [
        ("trace", [{"trace_id": "t1"}], "graph_trace_ids"),
        ("span", [{"trace_id": "t1", "id": "s1"}], "graph_span_entities"),
    ],
)
def test_graph_event_rows_project_not_assessed(observe_type, rows, scope_param):
    query, params = _run_rows(observe_type, rows)
    _assert_projection(query, params)
    assert "AS graph_not_assessed" in query
    assert ") AS graph_eval" in query
    for column in ("target_type", "status", "skipped_reason"):
        assert column in query
    window = query.split("(toString(trace_id), id) IN (")[1]
    assert "custom_eval_config_id = toUUID(%(graph_eval_config_id)s)" in window
    assert "created_at >= %(graph_start_date)s" in window
    # scoping retained
    assert scope_param in params
    assert params["graph_project_id"] == "22222222-2222-2222-2222-222222222222"
    assert params["graph_eval_config_id"] == "11111111-1111-1111-1111-111111111111"
    assert "LIMIT 1 BY id" in query


def test_graph_event_rows_keep_working_on_v2_logger():
    analytics = _Analytics()
    with override_settings(CH25_EVAL_LOGGER_TABLE=V2):
        gd._finite_eval_rows(
            analytics=analytics,
            sample=_sample([{"trace_id": "t1"}]),
            observe_type="trace",
            eval_config_id="c",
            project_id="p",
            started=gd.monotonic(),
        )
    query, params = analytics.calls[0]
    _assert_projection(query, params)
    assert "'completed' AS status" in query
    assert "CAST(NULL AS Nullable(String)) AS skipped_reason" in query
    assert "is_deleted AS graph_is_deleted" in query
    assert "FROM tracer_eval_logger_v2" in query
    assert params["graph_project_id"] == "p"


def test_graph_event_rows_return_target_identity():
    # The count needs each row's target, so the outer SELECT returns it.
    query, _ = _run_rows("span", [{"trace_id": "t1", "id": "s1"}])
    assert (
        "output_str_list, error,\n        trace_id, observation_span_id, target_type,"
    ) in query


def test_bucket_values_skip_not_assessed_never_zero():
    rows = [
        {"created_at": START, "output_float": 0.5, "graph_not_assessed": 0},
        {"created_at": START, "output_float": 0.0, "graph_not_assessed": 1},
    ]
    values = gd._eval_bucket_values(rows, interval="hour", output_type="SCORE")
    assert list(values.values()) == [(50.0, 1)]
    only_late = gd._eval_bucket_values(rows[1:], interval="hour", output_type="SCORE")
    assert only_late == {}


def test_finite_eval_graph_reports_not_assessed_count():
    class A(_Analytics):
        def execute_ch_query(self, query, params, **kwargs):
            def row(span, late, value):
                return {
                    "created_at": START,
                    "output_float": value,
                    "graph_not_assessed": late,
                    "trace_id": "t1",
                    "observation_span_id": span,
                    "target_type": "span",
                }

            return mock.Mock(
                data=[
                    row("s1", 0, 1.0),
                    row("s2", 1, 0.0),
                    # a retry of the same late (span, config): counted once
                    row("s2", 1, 0.0),
                    row("s3", 1, 0.0),
                ]
            )

    with override_settings(CH25_EVAL_LOGGER_TABLE=LEGACY):
        out = gd._finite_eval_graph(
            analytics=A(),
            sample=_sample([{"trace_id": "t1", "id": "s1"}]),
            observe_type="span",
            interval="day",
            req_data_config={"id": "c", "eval_output_type": "SCORE"},
            project_id="p",
            started=gd.monotonic(),
        )
    assert out["not_assessed_count"] == 2
