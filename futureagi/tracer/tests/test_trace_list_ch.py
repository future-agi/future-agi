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


class TestLateRootAndRollup:
    def test_v2_rollup_join_has_no_date_window_and_projects_span_name(self, project_id):
        builder = TraceListQueryBuilderV2(
            project_id=project_id,
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            "2026-11-09T10:00:00+00:00",
                            "2026-11-09T11:00:00+00:00",
                        ],
                    },
                }
            ],
        )
        rollup_sql = builder._trace_rollup_join_sql("page")
        assert "%(start_date)s" not in rollup_sql
        assert "%(end_date)s" not in rollup_sql
        assert "%(page_rollup_trace_identities)s" in rollup_sql

        query, _params = builder.build()
        assert "span_name" in query
