"""The eval-quality projection: scope, persisted late skips, and the readers
routed through it.

* Every ClickHouse late-span lookup takes a project or org scope; a reader
  with none fails or reads no spans, never an unscoped spans scan.
* Postgres treats a persisted late-input skip (status 'skipped' with the late
  skip reason) as not assessed, like the ClickHouse expression.
* The remaining quality readers leave not-assessed evals out of their scores
  and expose a not-assessed count, never a silent zero.

SQL-string and source checks, plus Django querysets compiled without running.
"""

from __future__ import annotations

import inspect
import math
import re
from datetime import datetime
from types import SimpleNamespace

import pytest

from tracer.services import eval_quality as eq
from tracer.utils.late_span import SKIP_REASON

pytestmark = pytest.mark.unit

V2_SOURCE = (
    "(SELECT *, 'completed' AS status, "
    "CAST(NULL AS Nullable(String)) AS skipped_reason "
    "FROM tracer_eval_logger_v2 FINAL) AS e"
)


# ---------------------------------------------------------------------------
# The ClickHouse projection takes a scope, always
# ---------------------------------------------------------------------------


class TestClickHouseScope:
    def test_no_scope_is_refused(self):
        with pytest.raises(ValueError, match="project or org scope"):
            eq.ch_eval_not_assessed_expr("e", "SELECT 1")

    def test_two_scopes_are_refused(self):
        with pytest.raises(ValueError, match="project or org scope"):
            eq.ch_eval_not_assessed_expr(
                "e", "SELECT 1", project_param="p", project_ids_param="ps"
            )

    def test_project_scope(self):
        sql, params = eq.ch_eval_not_assessed_expr("e", "SELECT 1", project_param="pid")
        assert "FROM spans FINAL WHERE project_id = toUUID(%(pid)s) AND" in sql
        assert params["late_skip_reason"] == SKIP_REASON

    def test_org_scope(self):
        sql, _ = eq.ch_eval_not_assessed_expr(
            "e", "SELECT 1", project_ids_param="project_ids"
        )
        assert "FROM spans FINAL WHERE project_id IN %(project_ids)s AND" in sql
        assert "toUUID(" not in sql.split("FROM spans FINAL", 1)[1].split("AND", 1)[0]

    def test_scored_expr_is_scoped_too(self):
        with pytest.raises(ValueError):
            eq.ch_eval_scored_expr("e", "SELECT 1")

    def test_late_skip_only_reads_no_spans(self):
        sql, params = eq.ch_eval_late_skip_expr("e")
        assert "spans" not in sql
        assert "e.skipped_reason" in sql and "e.status" in sql
        assert params == {"late_skip_reason": SKIP_REASON}

    def test_rows_source_synthesizes_v2_lifecycle(self):
        assert eq.ch_eval_rows_source("tracer_eval_logger", "e") == (
            "tracer_eval_logger AS e"
        )
        assert eq.ch_eval_rows_source("tracer_eval_logger", "e", final=True) == (
            "tracer_eval_logger AS e FINAL"
        )
        assert (
            eq.ch_eval_rows_source("tracer_eval_logger_v2", "e", final=True)
            == V2_SOURCE
        )
        with pytest.raises(ValueError):
            eq.ch_eval_rows_source("t; DROP", "e")


class TestQueryServiceScope:
    def test_unscoped_read_raises(self):
        from tracer.services.clickhouse.query_service import _eval_not_assessed

        with pytest.raises(ValueError, match="project scope"):
            _eval_not_assessed("latest_eval", "SELECT 1", None)

    def test_scoped_read_binds_the_project(self):
        from tracer.services.clickhouse.query_service import _eval_not_assessed

        sql, params = _eval_not_assessed("latest_eval", "SELECT 1", "p1")
        assert "project_id = toUUID(%(project_id)s)" in sql
        assert params["project_id"] == "p1"

    def test_no_string_rewrite_of_the_scope(self):
        from tracer.services.clickhouse import query_service

        src = inspect.getsource(query_service._eval_not_assessed)
        assert ".replace(" not in src


class TestFilterBuilderScope:
    HAS_EVAL = [
        {
            "column_id": "has_eval",
            "filter_config": {
                "filter_type": "boolean",
                "filter_op": "equals",
                "filter_value": True,
            },
        }
    ]

    def test_unscoped_builder_never_scans_spans(self, settings):
        from tracer.services.clickhouse.query_builders.filters import (
            ClickHouseFilterBuilder,
        )

        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, params = ClickHouseFilterBuilder().translate(self.HAS_EVAL)
        assert "FROM spans" not in where
        # the persisted late-skip branch still applies
        assert "AND NOT ifNull((lower(ifNull(latest_eval.status, ''))" in where
        assert params["late_skip_reason"] == SKIP_REASON
        assert "late_key" not in params

    def test_project_and_org_scopes(self, settings):
        from tracer.services.clickhouse.query_builders.filters import (
            ClickHouseFilterBuilder,
        )

        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, _ = ClickHouseFilterBuilder(project_id="p1").translate(self.HAS_EVAL)
        assert "FROM spans FINAL WHERE project_id = toUUID(%(project_id)s) AND" in where
        where, _ = ClickHouseFilterBuilder(project_ids=["p1", "p2"]).translate(
            self.HAS_EVAL
        )
        assert "FROM spans FINAL WHERE project_id IN %(project_ids)s AND" in where

    def test_no_assert_or_string_rewrite(self):
        from tracer.services.clickhouse.query_builders.filters import (
            ClickHouseFilterBuilder,
        )

        src = inspect.getsource(ClickHouseFilterBuilder._eval_not_assessed_sql)
        assert "assert " not in src
        assert ".replace(" not in src


class TestSpanListScope:
    def _layer(self, **scope):
        from tracer.services.clickhouse.query_builders.span_list import (
            late_not_assessed_layer,
        )

        builder = SimpleNamespace(
            project_ids=scope.get("project_ids"), project_id=scope.get("project_id")
        )
        return late_not_assessed_layer(
            builder, "(SELECT 1)", "tracer_eval_logger", "1 = 1"
        )

    def test_unscoped_reads_no_spans(self):
        layer, params = self._layer()
        assert "FROM spans" not in layer
        assert params == {"late_skip_reason": SKIP_REASON}

    def test_scoped(self):
        layer, params = self._layer(project_ids=["a", "b"])
        assert "WHERE project_id IN %(project_ids)s AND" in layer
        assert params["project_ids"] == ("a", "b")
        layer, params = self._layer(project_id="a")
        assert "WHERE project_id = toUUID(%(project_id)s) AND" in layer
        assert params["project_id"] == "a"


# ---------------------------------------------------------------------------
# Postgres: a persisted late-input skip is not assessed
# ---------------------------------------------------------------------------


def _sql(queryset):
    return str(queryset.query)


class TestPostgresSkipBranch:
    def test_scored_q_excludes_a_persisted_late_skip(self):
        from tracer.models.observation_span import EvalLogger

        sql = _sql(EvalLogger.objects.filter(eq.pg_scored_q("observation_span__")))
        assert "fi.trial.after_deadline" in sql
        assert '"tracer_eval_logger"."skipped_reason"' in sql
        assert '"tracer_eval_logger"."status"' in sql
        assert "NOT" in sql

    def test_not_assessed_q_includes_a_persisted_late_skip(self):
        from tracer.models.observation_span import EvalLogger

        sql = _sql(
            EvalLogger.objects.filter(eq.pg_not_assessed_q("observation_span__"))
        )
        assert '"tracer_eval_logger"."skipped_reason"' in sql
        assert "fi.trial.after_deadline" in sql

    def test_a_span_queryset_has_no_eval_row_branch(self):
        from tracer.models.observation_span import ObservationSpan

        sql = _sql(ObservationSpan._base_manager.filter(eq.pg_not_assessed_q()))
        assert "skipped_reason" not in sql

    def test_eval_prefix_is_derived_from_the_span_path(self):
        assert eq._eval_prefix_for("observation_span__") == ""
        assert eq._eval_prefix_for("eval_logger__observation_span__") == (
            "eval_logger__"
        )
        assert eq._eval_prefix_for("") is None

    def test_raw_fragment_has_both_branches_and_no_params(self):
        sql = eq.pg_raw_not_assessed_sql("e")
        assert "late_os.id = e.observation_span_id" in sql
        assert "(late_os.span_attributes -> 'fi.trial.after_deadline')" in sql
        assert "IN ('true'::jsonb, '\"true\"'::jsonb)" in sql
        assert "COALESCE(e.status, '') = 'skipped'" in sql
        assert f"COALESCE(e.skipped_reason, '') = '{SKIP_REASON}'" in sql
        assert "%" not in sql
        assert eq.pg_raw_scored_sql("e") == f"(NOT {sql})"
        custom = eq.pg_raw_not_assessed_sql("el", span_id_sql="os.id")
        assert "late_os.id = os.id" in custom
        for bad in ("e;", "1e", "e.x.y"):
            with pytest.raises(ValueError):
                eq.pg_raw_not_assessed_sql(bad)
        with pytest.raises(ValueError):
            eq.pg_raw_not_assessed_sql("e", span_id_sql="os.id OR 1=1")

    def test_late_span_sql_matches_the_clickhouse_expression(self):
        from model_hub.utils.SQL_queries import late_span_sql

        scored, params = late_span_sql("e.observation_span_id", eval_alias="e")
        late, late_params = late_span_sql(
            "e.observation_span_id", late=True, eval_alias="e"
        )
        assert params == [] and late_params == []
        assert late == eq.pg_raw_not_assessed_sql(
            "e", span_id_sql="e.observation_span_id"
        )
        assert scored == f"(NOT {late})"
        assert "e.skipped_reason" in late


# ---------------------------------------------------------------------------
# Python helpers
# ---------------------------------------------------------------------------


class TestPythonHelpers:
    def test_scored_value_never_reads_not_assessed_as_zero(self):
        assert eq.scored_value(None, 2) is None
        assert eq.scored_value(math.nan, 1) is None
        assert eq.scored_value(None, 0) == 0
        assert eq.scored_value(None, 0, empty=None) is None
        assert eq.scored_value(0.5, 3) == 0.5
        assert eq.scored_value(0.0, 3) == 0.0

    def test_count_with_a_sql_flag_is_distinct_targets(self):
        rows = [
            {"observation_span_id": "s1", "target_type": "span", "late": 1},
            {"observation_span_id": "s1", "target_type": "span", "late": 1},
            {"observation_span_id": "s2", "target_type": "span", "late": 1},
            {"observation_span_id": "s3", "target_type": "span", "late": 0},
        ]
        assert eq.not_assessed_count(rows, flag="late") == 2


# ---------------------------------------------------------------------------
# The readers routed through the projection
# ---------------------------------------------------------------------------


class TestRawSqlReaders:
    def test_evals_insight_query(self, monkeypatch):
        from tracer.utils.sql_queries import SQL_query_handler

        captured = {}

        def fake(query, params=None):
            captured["query"], captured["params"] = query, params
            return []

        monkeypatch.setattr(SQL_query_handler, "execute_query", fake)
        SQL_query_handler.evals_insight_query("pv-1")
        query = captured["query"]
        assert f"{eq.pg_raw_not_assessed_sql('flag_scan')} AS not_assessed" in query
        assert query.count(eq.pg_raw_scored_sql("logger")) == 2
        assert eq.pg_raw_scored_sql("total_scan") in query
        assert "FILTER (WHERE NOT logger.not_assessed) AS total_count" in query
        # appended last, so the positional base.* columns keep their index
        tail = query.rsplit("SELECT", 1)[1]
        assert tail.index("AS failed_trace_ids") < tail.index("AS not_assessed_count")
        assert captured["params"] == ("pv-1",) * 4
        assert query.count("%s") == 4

    def test_run_insights_expose_the_count(self):
        from tracer.views import project_version

        src = inspect.getsource(project_version)
        assert "not_assessed_count = row[10] if len(row) > 10 else 0" in src
        assert '"not_assessed_count": not_assessed_count,' in src

    def test_socket_eval_averages(self):
        from tracer import socket

        src = inspect.getsource(socket.GraphDataConsumer.send_evaluation_data)
        # Quote-agnostic: the formatter re-quotes f-string replacement fields.
        src = src.replace("'", '"')
        assert '{pg_raw_scored_sql("tracer_eval_logger")}' in src
        assert '{pg_raw_scored_sql("el")}' in src

    def test_instant_eval_label_stays_write_side_identical(self):
        # The answer sync stores this label: projecting it would change stored
        # answers, so it is left unrouted (census ALLOWLIST) for a ruling.
        from tracer.services import instant_eval_summary as ies

        assert "late_os" not in ies.LABEL
        assert "fi.trial.after_deadline" not in ies.LABEL


def _pivot_counts(function):
    src = inspect.getsource(function)
    filters = len(re.findall(r"(?<!id__in=)EvalLogger\.objects\.filter\(", src))
    scored = src.count('pg_scored_q("observation_span__")')
    return filters, scored


class TestOrmReaders:
    @pytest.mark.parametrize(
        "path",
        [
            "tracer.views.project_version:ProjectVersionView.project_version_winner",
            "tracer.views.project_version:ProjectVersionView.get_export_data",
            "tracer.views.project_version:ProjectVersionView.get_run_insights",
            "tracer.views.project_version:ProjectVersionView.list_runs",
            "tracer.views.trace:TraceView.populate_call_logs_result",
            "tracer.views.trace:TraceView.get_eval_configs",
            "tracer.views.trace:TraceView.compare_traces",
            "tracer.views.trace:TraceView.get_trace_id_by_index",
            "tracer.views.observation_span:ObservationSpanView.get_trace_id_by_index_spans_as_base",
            "tracer.views.observation_span:ObservationSpanView.get_trace_id_by_index_spans_as_observe",
        ],
    )
    def test_every_score_pivot_filters_scored_evals(self, path):
        import importlib

        module_name, qualname = path.split(":")
        target = importlib.import_module(module_name)
        for part in qualname.split("."):
            target = getattr(target, part)
        filters, scored = _pivot_counts(target)
        assert filters > 0, path
        assert scored == filters, path

    def test_span_eval_counts(self):
        from tracer.views import observation_span

        src = inspect.getsource(observation_span.fetch_evals_count)
        assert 'filter=pg_scored_q("observation_span__")' in src
        assert 'filter=pg_not_assessed_q("observation_span__")' in src

    def test_span_drawer_marks_not_assessed(self):
        from tracer.views.observation_span import ObservationSpanView

        src = inspect.getsource(ObservationSpanView.retrieve_loading)
        assert "is_not_assessed(" in src
        assert "**not_assessed_marker(1)" in src

    def test_pg_eval_graph_aggregation(self):
        from tracer.utils import graphs_optimized

        src = inspect.getsource(graphs_optimized._aggregate_for_standard_view)
        assert 'queryset = queryset.filter(pg_scored_q("observation_span__"))' in src


class TestClickHouseReaders:
    def test_users_list_values_never_read_not_assessed_as_zero(self):
        from tracer.services.users_list_manager import UsersListManager

        manager = object.__new__(UsersListManager)
        manager._native_filter_values_by_user = {}
        rows = [{"end_user_id": "u1"}, {"end_user_id": "u2"}, {"end_user_id": "u3"}]
        manager._apply_evals(
            rows,
            {
                "u1": {
                    "bool_eval_pass_rate": None,
                    "avg_output_float": None,
                    "not_assessed_count": 2,
                },
                "u2": {
                    "bool_eval_pass_rate": 50.0,
                    "avg_output_float": 0.25,
                    "not_assessed_count": 1,
                },
            },
        )
        assert rows[0]["bool_eval_pass_rate"] is None
        assert rows[0]["avg_output_float"] is None
        assert rows[0]["not_assessed_count"] == 2
        assert rows[1]["bool_eval_pass_rate"] == 50.0
        assert rows[1]["not_assessed_count"] == 1
        # no evals at all keeps the existing 0
        assert rows[2]["bool_eval_pass_rate"] == 0
        assert rows[2]["not_assessed_count"] == 0

    @pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
    def test_users_list_eval_query_never_returns_nan(self, settings, table):
        import uuid

        from tracer.services.clickhouse.query_builders.user_list import (
            UserListQueryBuilder,
        )

        settings.CH25_EVAL_LOGGER_TABLE = table
        project = str(uuid.UUID(int=11))
        sql, _ = UserListQueryBuilder(
            organization_id=str(uuid.uuid4()), project_ids=[project]
        ).build_eval_query(
            [str(uuid.UUID(int=31))],
            allowed_eval_config_ids_by_project={project: [str(uuid.UUID(int=1))]},
        )
        assert "ifNotFinite(avgIf(eval_scan.output_float, NOT " in sql
        rate = sql.split("AS bool_eval_pass_rate", 1)[0].rsplit(
            "ut.end_user_id AS end_user_id", 1
        )[1]
        assert "ifNotFinite(" in rate
        if table.endswith("_v2"):
            assert "FROM tracer_eval_logger_v2 FINAL) AS eval_scan" in sql

    def test_session_eval_logs_flag_not_assessed(self):
        from tracer.views import trace_session

        src = inspect.getsource(trace_session)
        assert 'el_logs_source = ch_eval_rows_source(el_table, "eval_scan")' in src
        assert "FROM {el_logs_source}" in src
        assert 'status = "not_assessed"' in src

    @pytest.mark.parametrize("output_type", ["SCORE", "PASS_FAIL"])
    def test_monitor_eval_values_leave_out_late_spans(self, output_type):
        from tracer.services.clickhouse.query_builders.monitor_metrics import (
            MonitorMetricsQueryBuilder,
        )

        builder = MonitorMetricsQueryBuilder(
            project_id="00000000-0000-0000-0000-0000000000aa",
            eval_config_id="22222222-2222-2222-2222-222222222222",
            eval_output_type=output_type,
            threshold_metric_value="Passed",
        )
        sql, params = builder.build_metric_value_query(
            "evaluation_metrics", datetime(2026, 8, 1), datetime(2026, 8, 8)
        )
        late_sql, _ = eq.ch_scored_predicate(("", "v1"))
        spans = sql.split("INNER JOIN (", 1)[1].split(") AS sp", 1)[0]
        assert late_sql in spans
        assert params["late_key"] == "fi.trial.after_deadline"

    def test_monitor_v2_rewrites_the_late_predicate(self):
        from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
            MonitorMetricsQueryBuilderV2,
        )

        sql, _ = MonitorMetricsQueryBuilderV2(
            project_id="00000000-0000-0000-0000-0000000000aa",
            eval_config_id="22222222-2222-2222-2222-222222222222",
            eval_output_type="SCORE",
        ).build_metric_value_query(
            "evaluation_metrics", datetime(2026, 8, 1), datetime(2026, 8, 8)
        )
        assert "mapContains(attrs_bool, %(late_key)s)" in sql
        assert "span_attr_bool" not in sql
