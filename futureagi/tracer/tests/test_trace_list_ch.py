"""
Tests for TraceListQueryBuilder enhancements — Phase 1C/1D.

Unit tests on the query builder (SQL generation + params),
not e2e API tests — the CH infrastructure is already tested elsewhere.
"""

import uuid

import pytest
from django.test import override_settings

from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)


@pytest.fixture
def project_id():
    return str(uuid.uuid4())


class TestSearch:
    def test_search_uses_bounded_latest_state_filter(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            search="hello world",
        )
        query, params = builder.build_filter_match_query(["trace-a"])
        assert builder.supports_bounded_filter_scan() is True
        assert "latest_column_value_0" in query
        assert "positionUTF8(lowerUTF8" in query
        assert params["latest_filter_param_0"] == "hello world"

    def test_search_none_omits_filter(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build()
        assert "ILIKE" not in query
        assert "search" not in params

    def test_search_empty_string_omits_filter(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, search="")
        query, params = builder.build()
        assert "ILIKE" not in query

    def test_search_count_does_not_use_legacy_scan(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            search="test",
        )
        with pytest.raises(ValueError, match="bounded_search_required"):
            builder.build_count_query()


class TestConfigurableColumns:
    def test_columns_param_limits_select(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            columns=["status", "latency_ms", "cost"],
        )
        query, _ = builder.build()
        # Should have trace_id (always) + requested columns
        assert "trace_id" in query
        assert "status" in query
        assert "latency_ms" in query
        assert "cost" in query
        # Should NOT have unrequested columns
        assert "provider" not in query
        assert "input" not in query
        assert "output" not in query

    def test_columns_none_returns_all_light_columns(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, columns=None)
        query, _ = builder.build()
        # Should have all default LIGHT columns (no heavy: input, output, span_attr)
        assert "trace_name" in query
        assert "model" in query
        assert "provider" in query
        assert "cost" in query
        assert "latency_ms" in query

    def test_trace_id_always_included(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            columns=["cost"],
        )
        query, _ = builder.build()
        assert "trace_id" in query

    def test_unknown_columns_ignored(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            columns=["status", "nonexistent_column"],
        )
        query, _ = builder.build()
        assert "status" in query
        assert "nonexistent_column" not in query


class TestSpanCount:
    def test_span_count_query_returns_valid_sql(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        trace_ids = [str(uuid.uuid4()) for _ in range(3)]
        query, params = builder.build_span_count_query(trace_ids)

        assert "count() AS span_count" in query
        assert "countIf(status = 'ERROR') AS error_count" in query
        assert "GROUP BY trace_id" in query
        assert params["sc_trace_ids"] == tuple(trace_ids)

    def test_span_count_empty_trace_ids_returns_empty(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build_span_count_query([])
        assert query == ""
        assert params == {}

    def test_pivot_span_count_results(self):
        rows = [
            {"trace_id": "t1", "span_count": 5, "error_count": 1},
            {"trace_id": "t2", "span_count": 3, "error_count": 0},
        ]
        result = TraceListQueryBuilder.pivot_span_count_results(rows)
        assert result["t1"] == {"span_count": 5, "error_count": 1}
        assert result["t2"] == {"span_count": 3, "error_count": 0}

    def test_pivot_span_count_empty(self):
        result = TraceListQueryBuilder.pivot_span_count_results([])
        assert result == {}


class TestSearchAndColumns:
    def test_search_with_columns_still_uses_bounded_filter(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            search="error",
            columns=["status", "latency_ms"],
        )
        query, params = builder.build_filter_match_query(["trace-a"])
        assert "positionUTF8(lowerUTF8" in query
        assert params["latest_filter_param_0"] == "error"
        # Column selection remains presentation metadata; the finite candidate
        # classifier may safely return a superset of light fields.
        assert builder.columns == ["status", "latency_ms"]
        assert "status" in query
        assert "latency_ms" in query


class TestExistingBehaviorPreserved:
    """Ensure existing functionality isn't broken."""

    def test_default_sort_is_start_time_desc(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, _ = builder.build()
        assert "ORDER BY start_time DESC, trace_id DESC" in query
        assert "project_id DESC" not in query

    def test_multi_project_default_sort(self, project_id):
        builder = TraceListQueryBuilder(project_ids=[project_id, str(uuid.uuid4())])
        query, _ = builder.build()
        assert "ORDER BY start_time DESC, trace_id DESC, project_id DESC" in query

    def test_custom_sort_remains_unsupported(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            sort_params=[{"column_id": "latency", "direction": "desc"}],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()

    @pytest.mark.parametrize(
        "builder_cls", [TraceListQueryBuilderV2, ObserveTraceListQueryBuilderV2]
    )
    def test_v2_default_sort(self, project_id, builder_cls):
        query, _ = builder_cls(project_id=project_id).build()
        assert "ORDER BY start_time DESC, trace_id DESC" in query

    def test_pagination_params(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id, page_number=2, page_size=25
        )
        query, params = builder.build()
        # Prefix-fetch pagination: LIMIT covers [0, offset + 2*page_size);
        # the view dedups by trace_id and slices in Python (page_dedup.py).
        assert "OFFSET" not in query
        assert params["limit"] == 100  # offset 50 + 2 * page_size 25

    def test_root_span_filter(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, _ = builder.build()
        assert "parent_span_id IS NULL OR parent_span_id = ''" in query

    def test_project_scoping(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build()
        assert "project_id = %(project_id)s" in query
        assert params["project_id"] == project_id

    def test_eval_query_empty_when_no_config_ids(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build_eval_query(["t1", "t2"])
        assert query == ""

    def test_eval_query_empty_when_no_trace_ids(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, eval_config_ids=["ec1"])
        query, params = builder.build_eval_query([])
        assert query == ""

    def test_eval_query_built_when_both_provided(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, eval_config_ids=["ec1"])
        query, params = builder.build_eval_query(["t1"])
        assert "tracer_eval_logger" in query
        assert params["trace_ids"] == ("t1",)
        assert params["eval_config_ids"] == ("ec1",)


class TestEvalAveragingAcrossSpans:
    """Eval scores are aggregated per (trace, config) across ALL of the trace's
    spans — not the root span. The averaging happens in ``build_eval_query``
    (SQL ``avgIf``) and, for CHOICES, in ``pivot_eval_results``."""

    def test_eval_query_averages_across_spans(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, eval_config_ids=["ec1"])
        query, _ = builder.build_eval_query(["t1"])
        # SCORE = avg(output_float); PASS_FAIL = avg(output_bool as 0/100).
        assert "avgIf(\n                output_float" in query
        assert "output_bool = 1 THEN 100.0 ELSE 0.0" in query
        # One aggregated row per (trace, config) → averages every span's eval.
        assert "GROUP BY trace_id, custom_eval_config_id" in query

    _COLS = [
        "trace_id",
        "eval_config_id",
        "avg_score",
        "pass_rate",
        "success_count",
        "error_count",
        "eval_count",
        "str_lists",
        "skipped_count",
        "running_count",
        "pending_count",
        "skipped_reason",
    ]

    def _row(self, **kw):
        base = dict.fromkeys(self._COLS)
        base.update(
            trace_id="t1",
            eval_config_id="c1",
            success_count=0,
            error_count=0,
            eval_count=0,
            str_lists=[],
            skipped_count=0,
            running_count=0,
            pending_count=0,
        )
        base.update(kw)
        return base

    def _pivot(self, rows):
        return TraceListQueryBuilder.pivot_eval_results(rows, self._COLS)

    def test_choices_percentage_averaged_over_spans(self):
        # 3 spans: neutral, neutral, joy → neutral 66.67%, joy 33.33%.
        row = self._row(
            success_count=3,
            eval_count=3,
            str_lists=['["neutral"]', '["neutral"]', '["joy"]'],
        )
        pc = self._pivot([row])["t1"]["c1"]["per_choice"]
        assert pc["neutral"] == 66.67
        assert pc["joy"] == 33.33

    def test_score_avg_scaled_to_percentage(self):
        # avg(output_float)=0.6 (0-1 in CH) → 60.0 after ×100.
        row = self._row(avg_score=0.6, success_count=2, eval_count=2)
        assert self._pivot([row])["t1"]["c1"]["avg_score"] == 60.0

    def test_pass_rate_passthrough(self):
        # 1 pass + 1 fail across two spans → 50% pass rate.
        row = self._row(pass_rate=50.0, success_count=2, eval_count=2)
        assert self._pivot([row])["t1"]["c1"]["pass_rate"] == 50.0

    def test_all_errored_yields_error_marker(self):
        row = self._row(success_count=0, error_count=2, eval_count=2)
        assert self._pivot([row])["t1"]["c1"] == {"error": True}


class TestPerfQueryShapes:
    """Pin the OOM fixes: bounded top-N pagination, page-scoped eval dedup,
    and time-bounded trace-membership filter subqueries.

    Each shape below was measured against a 10M-span / 2M-trace / 10M-eval
    stress dataset; the pinned form is the one that stays within tens-to-
    hundreds of MiB instead of OOM-crashing the ClickHouse server.
    """

    def test_build_has_no_limit_by_trace_id(self, project_id):
        """Phase-1 pagination must be a bounded top-N: `LIMIT 1 BY trace_id`
        forced a full sort of every root span in the window (O(window) memory).
        The page is deduped by trace_id in Python instead."""
        builder = TraceListQueryBuilder(project_id=project_id)
        query, _ = builder.build()
        assert "LIMIT 1 BY trace_id" not in query
        assert "LIMIT %(limit)s" in query

    @pytest.mark.parametrize(
        ("eval_table", "version_column", "live_projection", "live_predicate"),
        [
            (
                "tracer_eval_logger",
                "_peerdb_version",
                "_peerdb_is_deleted AS latest_state_0",
                "latest_state_0 = 0 AND (latest_state_1 = 0 OR latest_state_1 IS NULL)",
            ),
            (
                "tracer_eval_logger_v2",
                "_version",
                "is_deleted AS latest_state_0",
                "latest_state_0 = 0",
            ),
        ],
    )
    def test_eval_query_dedups_page_slice_without_table_final(
        self,
        project_id,
        eval_table,
        version_column,
        live_projection,
        live_predicate,
    ):
        """Phase-2 must not run table-level FINAL (it merged the WHOLE eval
        table for a ~50-trace page). Dedup happens on the page-scoped slice via
        each table's physical version column, then applies its tombstone guard
        outside `LIMIT 1 BY id` so a deleted latest row cannot resurrect an
        older live version."""
        with override_settings(CH25_EVAL_LOGGER_TABLE=eval_table):
            builder = TraceListQueryBuilder(
                project_id=project_id,
                eval_config_ids=["ec1"],
            )
            builder.build()
            query, params = builder.build_eval_query(["t1"])

        assert f"{eval_table} FINAL" not in query
        assert f"FROM {eval_table}" in query
        assert f"ORDER BY {version_column} DESC" in query
        assert live_projection in query
        assert "LIMIT 1 BY id" in query
        assert f"WHERE {live_predicate}" in query
        assert query.index("LIMIT 1 BY id") < query.index(f"WHERE {live_predicate}")
        # Eval rows may arrive days or months after their trace. Page trace ids
        # plus config ids are the exact identity scope; applying the trace
        # window to eval.created_at silently drops legitimate late results.
        assert "created_at >= %(start_date)s - INTERVAL 1 DAY" not in query
        assert "start_date" not in params

    @pytest.mark.parametrize("fractional", [False, True], ids=["whole", "subsecond"])
    def test_membership_filter_subqueries_are_time_bounded(
        self, project_id, fractional
    ):
        """Trace-membership wraps (`trace_id IN (SELECT … FROM spans …)`) for
        system-metric/attr filters must carry the window's created_at lower
        bound — without it every filtered request scanned the project's entire
        span history. A whole-second bound keeps its historical text; a
        sub-second bound renders exactly via epoch microseconds."""
        from datetime import UTC, datetime, timedelta

        start = datetime(2026, 10, 20, 12, tzinfo=UTC)
        if fractional:
            start += timedelta(microseconds=500_001)
        end = start + timedelta(hours=1)
        builder = TraceListQueryBuilder(
            project_id=project_id,
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [start.isoformat(), end.isoformat()],
                    },
                },
                {
                    "column_id": "model",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4o",
                    },
                },
            ],
        )
        query, params = builder.build()
        sub = query.split("trace_id IN (")[1]
        historical = "created_at >= %(start_date)s - INTERVAL 1 DAY"
        exact = (
            "created_at >= fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC')"
            " - INTERVAL 1 DAY"
        )
        if fractional:
            assert exact in sub and historical not in sub
            epoch = datetime(1970, 1, 1, tzinfo=UTC)
            assert params["start_date_exact_us"] == (start - epoch) // timedelta(
                microseconds=1
            )
        else:
            assert historical in sub and exact not in sub
            assert "start_date_exact_us" not in params

    def test_span_date_scope_defaults_off_for_other_builders(self, project_id):
        """The membership time bound is opt-in: a compiler constructed without
        `span_date_scope` (every non-trace-list builder) emits byte-identical
        SQL to before, so callers that never bind %(start_date)s don't break."""
        from tracer.services.clickhouse.query_builders.filters import (
            ClickHouseFilterBuilder,
        )

        fb = ClickHouseFilterBuilder(table="spans", project_id=project_id)
        where, _ = fb.translate(
            [
                {
                    "column_id": "model",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4o",
                    },
                }
            ]
        )
        assert "created_at >= %(start_date)s" not in where


class TestUsageSortedSingleQuery:
    """Usage-sorted trace reads compute page rows and exact total in one scan."""

    def test_include_total_adds_window_count_while_default_is_unchanged(
        self, project_id
    ):
        builder = ObserveTraceListQueryBuilderV2(
            project_id=project_id,
            page_number=0,
            page_size=10,
        )
        sort = [{"column_id": "cost", "direction": "asc"}]

        plain_sql, _ = builder.build_usage_sorted_query(sort)
        assert "count() OVER () AS _total_rows" not in plain_sql

        with_total_sql, _ = builder.build_usage_sorted_query(sort, include_total=True)
        assert "SELECT *, count() OVER () AS _total_rows FROM (" in with_total_sql

        count_sql, _ = builder.build_usage_sorted_query(sort, count_only=True)
        assert count_sql.startswith("SELECT count() AS total FROM (")

    def test_outer_final_read_is_bounded_by_window(self, project_id):
        from datetime import datetime, timedelta

        from tracer.services.clickhouse.query_builders.base import _unix_microseconds
        from tracer.services.clickhouse.query_builders.filter_seed_witness import (
            ceil_hour,
            floor_hour,
        )
        from tracer.services.clickhouse.v2.query_builders.observe_usage import (
            _SPAN_BOUND_MAX,
            _SPAN_BOUND_MIN,
        )
        from tracer.services.clickhouse.v2.query_builders.why_compare import (
            TRACE_LOOKBACK,
        )

        start = datetime(2026, 10, 15, 10, 23, 0)
        end = datetime(2026, 10, 15, 11, 45, 0)
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2026-10-15T10:23:00Z",
                        "2026-10-15T11:45:00Z",
                    ],
                },
            }
        ]
        builder = ObserveTraceListQueryBuilderV2(
            project_id=project_id,
            filters=filters,
            page_number=0,
            page_size=10,
        )
        sort = [{"column_id": "cost", "direction": "desc"}]

        plain_sql, plain_params = builder.build_usage_sorted_query(sort)
        total_sql, total_params = builder.build_usage_sorted_query(
            sort, include_total=True
        )
        count_sql, count_params = builder.build_usage_sorted_query(
            sort, count_only=True
        )

        expected_floor = _unix_microseconds(floor_hour(start) - TRACE_LOOKBACK)
        expected_ceil = _unix_microseconds(ceil_hour(end) + TRACE_LOOKBACK)

        for sql, params in (
            (plain_sql, plain_params),
            (total_sql, total_params),
            (count_sql, count_params),
        ):
            outer_idx = sql.index("FROM spans FINAL")
            inner_idx = sql.index("AND trace_id IN (")
            outer_prewhere = sql[outer_idx:inner_idx]
            assert (
                "start_time >= fromUnixTimestamp64Micro(%(usage_span_floor_us)s)"
                in outer_prewhere
            )
            assert (
                "start_time < fromUnixTimestamp64Micro(%(usage_span_ceil_us)s)"
                in outer_prewhere
            )
            assert params["usage_span_floor_us"] == expected_floor
            assert params["usage_span_ceil_us"] == expected_ceil

        extreme_filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "0001-01-01T00:00:00Z",
                        "9999-12-31T23:59:59Z",
                    ],
                },
            }
        ]
        extreme_builder = ObserveTraceListQueryBuilderV2(
            project_id=project_id,
            filters=extreme_filters,
            page_number=0,
            page_size=10,
        )
        _, extreme_params = extreme_builder.build_usage_sorted_query(sort)
        assert extreme_params["usage_span_floor_us"] == _unix_microseconds(
            _SPAN_BOUND_MIN
        )
        clamped_upper = _SPAN_BOUND_MAX - TRACE_LOOKBACK - timedelta(hours=1)
        assert extreme_params["usage_span_ceil_us"] == _unix_microseconds(
            ceil_hour(clamped_upper) + TRACE_LOOKBACK
        )

    def test_view_uses_single_query_for_nonempty_and_empty_page0_and_falls_back_past_end(
        self, project_id
    ):
        from datetime import UTC, datetime
        from types import SimpleNamespace
        from unittest import mock

        from tracer.services.clickhouse.query_service import QueryResult
        from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
        from tracer.views.trace import TraceView

        def run_case(
            *,
            page_number: int,
            page_rows: list[dict],
            content_rows: list[dict] | None = None,
            fallback_total: int = 0,
            raise_deadline: bool = False,
            bounded_export: bool = False,
        ):
            view = TraceView.__new__(TraceView)
            view._gm = SimpleNamespace(
                success_response=lambda payload: ("ok", payload),
                custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
            )
            org = SimpleNamespace(id="org-a")
            request = SimpleNamespace(
                organization=org,
                user=SimpleNamespace(organization=org),
                query_params={},
            )
            calls = []

            def fake_execute(sql, params, **kwargs):
                calls.append((sql, kwargs))
                if raise_deadline:
                    raise ReadDeadlineExceeded("usage sort timed out")
                if sql.startswith("SELECT count() AS total FROM ("):
                    return QueryResult(
                        [{"total": fallback_total}], 1, "clickhouse", 1.0
                    )
                if "count() OVER () AS _total_rows" in sql:
                    return QueryResult(
                        [dict(r) for r in page_rows], len(page_rows), "clickhouse", 1.0
                    )
                if content_rows is not None and "attrs_string" in sql:
                    return QueryResult(
                        [dict(r) for r in content_rows],
                        len(content_rows),
                        "clickhouse",
                        1.0,
                    )
                return QueryResult([], 0, "clickhouse", 1.0)

            analytics = mock.MagicMock()
            analytics.execute_ch_query.side_effect = fake_execute
            with (
                mock.patch("tracer.views.trace.CustomEvalConfig") as eval_config,
                mock.patch(
                    "tracer.views.trace.get_annotation_labels_for_project",
                    return_value=[],
                ),
                mock.patch(
                    "tracer.views.trace._build_annotation_map_from_scores",
                    return_value={},
                ),
                mock.patch(
                    "tracer.services.simulation_recordings.spans_may_link_a_call",
                    return_value=False,
                ),
            ):
                eval_config.objects.filter.return_value.select_related.return_value = []
                resp = view._list_traces_of_session_clickhouse(
                    request,
                    project_id=project_id,
                    validated_data={
                        "filters": [],
                        "sort_params": [{"column_id": "cost", "direction": "asc"}],
                        "page_number": page_number,
                        "page_size": 10,
                    },
                    analytics=analytics,
                    org_project_ids=None,
                    org=org,
                    bounded_export=bounded_export,
                )
            return resp, calls

        # Case 1: empty page 0 -> single ClickHouse query, total_rows == 0.
        resp0, calls0 = run_case(page_number=0, page_rows=[])
        assert resp0[0] == "ok"
        assert resp0[1]["metadata"]["total_rows"] == 0
        assert len(calls0) == 1
        assert "count() OVER () AS _total_rows" in calls0[0][0]
        assert calls0[0][1]["server_execution_cap_ms"] > 0

        # Case 2: empty page past end (page_number > 0) -> falls back to count_only=True.
        resp_past, calls_past = run_case(page_number=2, page_rows=[], fallback_total=13)
        assert resp_past[0] == "ok"
        assert resp_past[1]["metadata"]["total_rows"] == 13
        assert len(calls_past) == 2
        assert calls_past[0][1]["server_execution_cap_ms"] > 0
        assert calls_past[1][0].startswith("SELECT count() AS total FROM (")
        assert calls_past[1][1]["server_execution_cap_ms"] > 0

        # Case 3: non-empty page -> reads _total_rows from Phase 1 without a
        # second count_only scan and strips _total_rows before serialization.
        start_time = datetime(2026, 12, 11, 10, 15, 0, tzinfo=UTC)
        start_hour = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
        root_identity = {
            "project_id": project_id,
            "trace_id": "trace-cost-1",
            "root_span_id": "span-root-1",
            "start_time": start_time,
            "_root_observation_type": "AGENT",
            "_root_service_name": "svc",
            "_root_start_hour": start_hour,
            "_root_version": 1,
        }
        session_id = str(uuid.uuid4())
        page_row = {
            **root_identity,
            "observation_type": "AGENT",
            "trace_name": "cost-trace",
            "span_name": "cost-trace",
            "status": "OK",
            "end_time": start_time,
            "latency_ms": 120.0,
            "model": "gpt-4o",
            "provider": "openai",
            "trace_session_id": session_id,
            "cost": 0.042,
            "total_tokens": 100,
            "prompt_tokens": 60,
            "completion_tokens": 40,
            "_total_rows": 13,
        }
        content_row = {
            **root_identity,
            "input": "hi",
            "output": "hello",
            "attrs_string": {},
            "attrs_number": {},
            "attrs_bool": {},
            "attributes_extra": "{}",
            "trace_tags": [],
            "has_resource_mark": 0,
            "metadata": "{}",
        }
        resp_nonempty, calls_nonempty = run_case(
            page_number=0, page_rows=[page_row], content_rows=[content_row]
        )
        assert resp_nonempty[0] == "ok"
        assert resp_nonempty[1]["metadata"]["total_rows"] == 13
        assert not any(
            sql.startswith("SELECT count() AS total FROM (")
            for sql, _ in calls_nonempty
        )
        usage_calls = [
            kwargs
            for sql, kwargs in calls_nonempty
            if "count() OVER () AS _total_rows" in sql
        ]
        assert len(usage_calls) == 1
        assert usage_calls[0]["server_execution_cap_ms"] > 0
        table_rows = resp_nonempty[1]["table"]
        assert len(table_rows) == 1
        assert "_total_rows" not in table_rows[0]
        # The row carries its session's id under the grid column's key.
        assert table_rows[0]["session_id"] == session_id
        assert "trace_session_id" not in table_rows[0]

        # The CSV export keeps its columns: no session id cell.
        resp_export, _ = run_case(
            page_number=0,
            page_rows=[page_row],
            content_rows=[content_row],
            bounded_export=True,
        )
        assert resp_export[0] == "ok"
        assert "session_id" not in resp_export[1]["table"][0]

        # Case 4: server execution cap timeout propagates ReadDeadlineExceeded.
        with pytest.raises(ReadDeadlineExceeded):
            run_case(page_number=0, page_rows=[], raise_deadline=True)

    def test_list_traces_of_session_usage_sort_timeout_returns_503(self, project_id):
        import inspect
        from types import SimpleNamespace
        from unittest import mock

        from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
        from tracer.views.trace import TraceView

        view = TraceView.__new__(TraceView)
        view._gm = SimpleNamespace(
            success_response=lambda payload: ("ok", payload),
            bad_request=lambda msg: ("bad_request", msg),
            custom_error_response=lambda status_code, message, **kwargs: (
                status_code,
                message,
                kwargs,
            ),
        )
        org = SimpleNamespace(id="org-a")
        request = SimpleNamespace(
            organization=org,
            user=SimpleNamespace(organization=org),
            query_params={},
            validated_query_data={
                "project_id": project_id,
                "filters": [],
                "sort_params": [{"column_id": "cost", "direction": "desc"}],
                "page_number": 0,
                "page_size": 10,
            },
        )
        analytics = mock.MagicMock()
        analytics.execute_ch_query.side_effect = ReadDeadlineExceeded(
            "usage sort timed out"
        )
        project = SimpleNamespace(id=project_id, trace_type="observe")
        project_qs = mock.MagicMock()
        project_qs.filter.return_value.first.return_value = project

        with (
            mock.patch("tracer.views.trace.apply_topic_filter", return_value=None),
            mock.patch(
                "tracer.views.trace._project_queryset_for_request",
                return_value=project_qs,
            ),
            mock.patch("tracer.views.trace.CustomEvalConfig") as eval_config,
            mock.patch(
                "tracer.views.trace.get_annotation_labels_for_project",
                return_value=[],
            ),
            mock.patch(
                "tracer.views.trace.V2AnalyticsQueryService",
                return_value=analytics,
            ),
            mock.patch("tracer.views.trace.logger") as mock_logger,
        ):
            eval_config.objects.filter.return_value.select_related.return_value = []
            status_code, _message, extra = inspect.unwrap(
                TraceView.list_traces_of_session
            )(view, request)

        analytics.execute_ch_query.assert_called_once()
        assert status_code == 503
        assert extra["code"] == "service_unavailable"
        warning_events = [
            call.args[0] for call in mock_logger.warning.call_args_list if call.args
        ]
        exception_events = [
            call.args[0] for call in mock_logger.exception.call_args_list if call.args
        ]
        assert "observe_trace_list_query_unavailable" in warning_events
        assert "observe_trace_list_request_failed" not in exception_events


_SESSION = uuid.UUID("5b0e6a5e-6f0a-5c1e-9d0c-3a7b6f2f7e11")


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"trace_session_id": _SESSION}, str(_SESSION)),
        ({"trace_session_id": str(_SESSION)}, str(_SESSION)),
        ({"trace_session_id": "00000000-0000-0000-0000-000000000000"}, None),
        ({"trace_session_id": ""}, None),
        ({"trace_session_id": None}, None),
        ({}, None),
    ],
    ids=["uuid", "uuid-string", "nil-uuid", "empty", "none", "missing"],
)
def test_trace_row_session_id(row, expected):
    from tracer.views.trace import _trace_row_session_id

    assert _trace_row_session_id(row) == expected
