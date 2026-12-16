"""SQL-string checks: span/trace list eval readers route through the
not-assessed (late-span) projection. No database, no ClickHouse."""

# ruff: noqa: E402
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import django

django.setup()

import pytest

from tracer.services.clickhouse.query_builders.span_list import SpanListQueryBuilder
from tracer.services.clickhouse.query_builders.trace_list import (
    TraceListQueryBuilder,
)

PROJECT = "00000000-0000-4000-8000-000000000001"


def _span(count_mode, project_ids=None, entities=True):
    kwargs = {"project_ids": project_ids} if project_ids else {"project_id": PROJECT}
    b = SpanListQueryBuilder(eval_config_ids=["cfg-1"], **kwargs)
    return b.build_eval_query(
        ["span-1"],
        span_entities=[("trace-1", "span-1")] if entities else None,
        count_mode=count_mode,
    )


def _trace(count_mode, project_ids=None):
    kwargs = {"project_ids": project_ids} if project_ids else {"project_id": PROJECT}
    b = TraceListQueryBuilder(eval_config_ids=["cfg-1"], **kwargs)
    return b.build_eval_query(["trace-1"], count_mode=count_mode)


def _flat(sql):
    return " ".join(sql.split())


CASES = [
    pytest.param(lambda: _span(False), id="span-pct"),
    pytest.param(lambda: _span(True), id="span-count"),
    pytest.param(lambda: _span(False, entities=False), id="span-noentity"),
    pytest.param(lambda: _trace(False), id="trace-pct"),
    pytest.param(lambda: _trace(True), id="trace-count"),
]


@pytest.mark.parametrize("build", CASES)
def test_not_assessed_predicate_and_params(build):
    sql, params = build()
    flat = _flat(sql)
    assert "%(late_skip_reason)s" in flat
    assert params["late_skip_reason"]
    assert "FROM spans FINAL" in flat
    assert "AS nk_not_assessed" in flat
    assert "countIf(nk_not_assessed) AS not_assessed_count" in flat
    # scoped params remain
    assert params["eval_config_ids"] == ("cfg-1",)
    assert params["project_id"] == PROJECT
    # every score/count figure excludes not-assessed rows
    assert flat.count("NOT nk_not_assessed") >= 8
    assert "countIf(NOT nk_not_assessed) AS eval_count" in flat
    assert "count() AS eval_count" not in flat


@pytest.mark.parametrize("build", CASES)
def test_late_span_lookup_bounded_by_eval_rows(build):
    sql, _ = build()
    flat = _flat(sql)
    window = flat.split("AND (toString(trace_id), id) IN (", 1)[1]
    assert window.startswith(
        "SELECT toString(trace_id), ifNull(observation_span_id, '')"
    )
    assert "FROM tracer_eval_logger WHERE" in window.split("late_span WHERE")[0]
    assert "custom_eval_config_id IN %(eval_config_ids)s" in window


def test_span_window_keeps_span_scope_and_created_floor():
    b = SpanListQueryBuilder(project_id=PROJECT, eval_config_ids=["cfg-1"])
    sql, params = b.build_eval_query(
        ["span-1"], created_after="2026-01-01", span_entities=[("t", "span-1")]
    )
    flat = _flat(sql)
    inner = flat.split("AND (toString(trace_id), id) IN (", 1)[1]
    assert "observation_span_id IN %(span_ids)s" in inner
    assert "toString(trace_id) IN %(eval_trace_ids)s" in inner
    assert "created_at >= %(evals_created_after)s" in inner
    assert params["evals_created_after"] == "2026-01-01"


def test_trace_window_keeps_trace_scope():
    sql, params = _trace(False)
    inner = _flat(sql).split("AND (toString(trace_id), id) IN (", 1)[1]
    assert "trace_id IN %(trace_ids)s" in inner
    assert params["trace_ids"] == ("trace-1",)


@pytest.mark.parametrize("fn", [_span, _trace])
def test_org_scope_binds_project_list(fn):
    sql, params = fn(False, project_ids=[PROJECT, "p2"])
    flat = _flat(sql)
    assert "project_id IN %(project_ids)s" in flat
    assert "toUUID(%(project_id)s)" not in flat
    assert params["project_ids"] == (PROJECT, "p2")


@pytest.mark.parametrize("build", [lambda: _span(True), lambda: _trace(True)])
def test_count_mode_latest_completed_ignores_late_rows(build):
    flat = _flat(build()[0])
    assert "AND NOT nk_not_assessed)" in flat  # completed predicate excludes late
    assert "AS completed_rank" in flat
    assert "pass_count" in flat and "fail_count" in flat


@pytest.mark.parametrize("build", [lambda: _span(False), lambda: _trace(False)])
def test_live_predicate_still_outside_collapse(build):
    flat = _flat(build()[0])
    assert flat.rfind("WHERE latest_") > flat.find("LIMIT 1 BY id")


def test_v2_table_projects_constant_lifecycle(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    for build in (lambda: _span(False), lambda: _trace(False)):
        flat = _flat(build()[0])
        assert "'completed' AS status" in flat
        assert "AS nk_not_assessed" in flat
