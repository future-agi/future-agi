"""ADD110 routing (group dash): ClickHouse eval-value filters and the dashboard
has_eval presence relation go through the eval-quality projection.

Pure SQL-string tests: no database, no ClickHouse.
"""

from __future__ import annotations

import uuid

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.tests.test_filter_builder_eval_rewrite import (
    _eval_filter,
    _patch_eval,
)
from tracer.utils.late_span import SKIP_REASON

pytestmark = pytest.mark.unit

LATE_MARKERS = (
    "late_span",
    "%(late_skip_reason)s",
    "FROM spans FINAL",
    "(toString(trace_id), id) IN (SELECT toString(eval_scan.trace_id)",
)


def _assert_not_assessed(sql, params, alias="latest_eval"):
    for marker in LATE_MARKERS:
        assert marker in sql, marker
    assert f"{alias}.target_type = 'span'" in sql
    assert params["late_skip_reason"] == SKIP_REASON
    assert "late_key" in params


def _eval_where(monkeypatch, output_type, op, value=None, builder=None, **kw):
    eval_id, cfg = _patch_eval(monkeypatch, output_type)
    builder = builder or ClickHouseFilterBuilder(project_id="p1", **kw)
    where, params = builder.translate(_eval_filter(eval_id, op, value))
    return where, params, cfg


class TestEvalValueFilterRouting:
    @pytest.mark.parametrize(
        "output_type,op,value",
        [
            ("SCORE", "greater_than", 50),
            ("SCORE", "between", [10, 90]),
            ("SCORE", "is_null", None),
            ("PASS_FAIL", "equals", "Passed"),
            ("CHOICE", "equals", "good"),
        ],
    )
    def test_value_filter_excludes_not_assessed(
        self, monkeypatch, settings, output_type, op, value
    ):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, params, cfg = _eval_where(monkeypatch, output_type, op, value)
        _assert_not_assessed(where, params)
        assert "AND NOT ifNull((latest_eval.target_type" in where
        # Outside the version collapse, like the live predicates.
        assert where.index("AND NOT ifNull(") > where.index(") AS latest_eval")
        # Scoped params and existing filters remain.
        assert "eval_scan.custom_eval_config_id IN %(" in where
        assert "AND error = 0" in where
        assert "project_id = toUUID(%(project_id)s)" in where
        assert tuple(cfg) in params.values()

    def test_window_is_bounded_by_the_same_eval_rows(self, monkeypatch, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, _, _ = _eval_where(
            monkeypatch,
            "SCORE",
            "greater_than",
            50,
            candidate_ids_param="cand",
        )
        window = where[where.index("AND (toString(trace_id), id) IN (") :]
        assert "custom_eval_config_id IN %(" in window
        assert "toString(eval_scan.trace_id) IN %(cand)s" in window
        assert "ifNull(eval_scan.observation_span_id, '')" in window

    def test_lifecycle_columns_projected_legacy(self, monkeypatch, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, _, _ = _eval_where(monkeypatch, "SCORE", "greater_than", 50)
        assert "eval_scan.target_type AS target_type" in where
        assert "eval_scan.skipped_reason AS skipped_reason" in where
        assert "eval_scan.status AS status" in where

    def test_v2_table_projects_empty_lifecycle(self, monkeypatch, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
        where, params, _ = _eval_where(monkeypatch, "SCORE", "greater_than", 50)
        assert "'' AS skipped_reason" in where
        assert "'' AS status" in where
        assert "eval_scan.skipped_reason" not in where
        assert "eval_scan.status" not in where
        _assert_not_assessed(where, params)

    def test_count_mode_keeps_single_status_column(self, monkeypatch, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, params, _ = _eval_where(
            monkeypatch, "PASS_FAIL", "equals", "Passed", eval_count_mode=True
        )
        assert where.count("eval_scan.status AS status") == 1
        _assert_not_assessed(where, params)

    def test_org_scope_uses_project_ids_tuple(self, monkeypatch, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        builder = ClickHouseFilterBuilder(project_ids=["p1", "p2"])
        where, params, _ = _eval_where(
            monkeypatch, "SCORE", "greater_than", 50, builder=builder
        )
        assert "toUUID(%(project_id)s)" not in where
        assert (
            "WHERE project_id IN %(project_ids)s AND (toString(trace_id), id)" in where
        )
        _assert_not_assessed(where, params)

    def test_span_mode(self, monkeypatch, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, params, _ = _eval_where(
            monkeypatch,
            "SCORE",
            "greater_than",
            50,
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN,
            candidate_entities_param="ents",
        )
        _assert_not_assessed(where, params)
        assert "notEmpty(toString(eval_scan.observation_span_id))" in where


class TestHasEvalRouting:
    def _where(self, value=True, **kw):
        builder = ClickHouseFilterBuilder(project_id="p1", **kw)
        return builder.translate(
            [
                {
                    "column_id": "has_eval",
                    "filter_config": {
                        "filter_type": "boolean",
                        "filter_op": "equals",
                        "filter_value": value,
                    },
                }
            ]
        )

    def test_trace_mode(self, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, params = self._where()
        _assert_not_assessed(where, params)
        assert "AND NOT ifNull((latest_eval.target_type" in where
        assert "sp.is_deleted = 0" in where
        assert "sp.project_id = %(project_id)s" in where

    def test_span_mode(self, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, params = self._where(
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN,
            candidate_entities_param="ents",
        )
        _assert_not_assessed(where, params)
        assert "toString(eval_scan.trace_id)" in where

    def test_negative_membership_keeps_exclusion(self, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        where, params = self._where(False, candidate_ids_param="cand")
        assert "trace_id NOT IN" in where
        _assert_not_assessed(where, params)

    def test_v2_table(self, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
        where, params = self._where()
        assert "'' AS skipped_reason" in where
        _assert_not_assessed(where, params)


class TestDashboardHasEvalRelation:
    def _builder(self, direct):
        config = {
            "organization_id": str(uuid.uuid4()),
            "workspace_id": str(uuid.uuid4()),
            "project_ids": [str(uuid.uuid4())],
            "time_range": {
                "custom_start": "2026-09-09T00:00:00Z",
                "custom_end": "2026-09-11T00:00:00Z",
            },
            "granularity": "day",
            "metrics": [],
            "filters": [],
        }
        builder = DashboardQueryBuilder(config)
        builder._direct_trace_project_scope_available = direct
        return builder

    @pytest.mark.parametrize("direct", [True, False])
    @pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
    def test_relation_excludes_not_assessed(self, settings, direct, table):
        settings.CH25_EVAL_LOGGER_TABLE = table
        params: dict = {}
        sql = self._builder(direct)._eval_presence_relation(params)
        _assert_not_assessed(sql, params)
        assert "AND NOT ifNull((latest_eval.target_type" in sql
        assert "WHERE project_id IN %(project_ids)s AND (toString(trace_id), id)" in sql
        assert "toUUID(%(project_id)s)" not in sql
        assert "eval_scan.observation_span_id" in sql
        if table.endswith("_v2"):
            assert "'' AS skipped_reason" in sql
        else:
            assert "eval_scan.skipped_reason AS skipped_reason" in sql
        if not direct:
            assert "IN %(project_ids)s" in sql

    @staticmethod
    def _window(sql):
        """The late-span lookup's eval window subquery, alone."""
        start = sql.index("AND (toString(trace_id), id) IN (")
        return sql[start : sql.index(") AS late_span", start)]

    @pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
    def test_window_is_bounded_to_the_dashboard_projects_direct(self, settings, table):
        settings.CH25_EVAL_LOGGER_TABLE = table
        params: dict = {}
        sql = self._builder(True)._eval_presence_relation(params)
        window = self._window(sql)
        # The eval rows in the window are only those on a trace of the
        # dashboard's projects (scoped_traces), never every tenant's evals.
        assert "eval_scan.trace_id IN (SELECT dashboard_scope_trace.trace_id" in window
        assert "PREWHERE trace_project_scan.project_id IN %(project_ids)s" in window
        # The scanned latest-eval rows carry the same bound.
        latest = sql[: sql.index("AND NOT ifNull((latest_eval.target_type")]
        assert latest.count("eval_scan.trace_id IN (SELECT dashboard_scope_trace") >= 1
        # The spans lookup is project-scoped too, never a full spans scan.
        assert "FROM spans FINAL WHERE project_id IN %(project_ids)s AND" in sql

    @pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
    def test_window_is_bounded_to_the_dashboard_projects_legacy(self, settings, table):
        settings.CH25_EVAL_LOGGER_TABLE = table
        params: dict = {}
        sql = self._builder(False)._eval_presence_relation(params)
        window = self._window(sql)
        assert (
            "dictGet('trace_dict', 'project_id', eval_scan.trace_id) IN %(project_ids)s"
        ) in window
        assert "FROM spans FINAL WHERE project_id IN %(project_ids)s AND" in sql

    def test_relation_builds_without_string_rewrites(self):
        import inspect

        src = inspect.getsource(DashboardQueryBuilder._eval_presence_relation)
        assert ".replace(" not in src
        assert "assert " not in src
        assert 'project_ids_param="project_ids"' in src
