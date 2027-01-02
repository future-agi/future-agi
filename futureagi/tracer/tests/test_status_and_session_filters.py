"""Regression tests for Trace Explorer Status and Session filters (TH-16840, TH-16841)."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest
from django import db as django_db
from django.db import DatabaseError

from tracer.models.trace_session import TraceSessionOverlay
from tracer.services.clickhouse import graph_dispatch
from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
    compile_exact_graph_row_predicates,
    match_condition_terms,
)
from tracer.services.clickhouse.query_builders.filters import (
    TRACE_ERROR_STATUS_IN_SQL,
    TRACE_ERROR_STATUS_PREDICATE,
    ClickHouseFilterBuilder,
    trace_status_filter_matches_error,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
    compile_span_filter_plans,
    compile_trace_filter_plans,
)
from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.services.clickhouse.v2.id_remap_sql import NIL_UUID
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.trace_session_dict_reader import (
    _UNMATCHED_SESSION_FILTER_UUID,
    resolve_session_filter_values,
)
from tracer.services.postgres_read_policy import ApplicationPostgresReadError
from tracer.tests.test_postgres_application_read_policy import FakePostgres

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
SESSION_UUID = "08cf98ec-fee1-5a21-bd18-fd4bc300cf39"
OLD_STRADDLER_UUID = "22222222-2222-4222-8222-222222222222"
NEW_STRADDLER_UUID = "33333333-3333-4333-8333-333333333333"
OVERLAY_UUID = "44444444-4444-4444-8444-444444444444"

END = datetime(2026, 8, 12, 12, 0)
START_30D = END - timedelta(days=30)
START_4M = END - timedelta(minutes=4)


def _time_filter(start: datetime = START_30D, end: datetime = END) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


def _status_filter(
    value: object = "OK",
    *,
    operation: str = "equals",
    col_type: str = "SYSTEM_METRIC",
) -> dict:
    config: dict[str, object] = {
        "filter_type": "text",
        "filter_op": operation,
        "filter_value": value,
    }
    if col_type:
        config["col_type"] = col_type
    return {"column_id": "status", "filter_config": config}


def _attribute_filter(
    key: str,
    value: object,
    *,
    operation: str = "equals",
    filter_type: str = "text",
) -> dict:
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": filter_type,
            "filter_op": operation,
            "filter_value": value,
        },
    }


def _session_filter(
    value: object,
    *,
    column_id: str = "session",
    operation: str = "in",
    col_type: str = "SYSTEM_METRIC",
    property_id: str | None = None,
) -> dict:
    config: dict[str, object] = {
        "filter_type": "text",
        "filter_op": operation,
        "filter_value": value,
    }
    if col_type:
        config["col_type"] = col_type
    item: dict[str, object] = {"column_id": column_id, "filter_config": config}
    if property_id is not None:
        item["property_id"] = property_id
    return item


def _patch_overlay_rows(
    monkeypatch,
    rows: list[str],
    *,
    pg: FakePostgres | None = None,
):
    fake_pg = pg or FakePostgres(outer=True)
    captured_queries: list[object] = []

    class OverlayQueryset:
        def filter(self, *args, **kwargs):
            captured_queries.append((args, kwargs))
            return self

        def values_list(self, field_name, *, flat=False):
            assert field_name == "trace_session_id"
            assert flat is True
            fake_pg.execute("SELECT overlay")
            return list(rows)

    class OverlayManager:
        def filter(self, *args, **kwargs):
            captured_queries.append((args, kwargs))
            return OverlayQueryset()

    monkeypatch.setattr(TraceSessionOverlay, "objects", OverlayManager())
    monkeypatch.setattr(django_db, "connection", fake_pg)
    monkeypatch.setattr(django_db.transaction, "atomic", fake_pg.atomic)
    return captured_queries, fake_pg


# ---------------------------------------------------------------------------
# TH-16840: Trace Status filter must evaluate on the canonical root span
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("operation", "value"),
    [
        ("equals", "OK"),
        ("in", ["OK"]),
        ("equals", "ERROR"),
        ("not_equals", "ERROR"),
        ("not_in", ["ERROR", "UNSET"]),
    ],
)
def test_compile_trace_filter_plans_scopes_native_status_to_root(
    operation: str,
    value: object,
) -> None:
    status_leaf = _status_filter(value, operation=operation)

    trace_plans = compile_trace_filter_plans([status_leaf])
    assert len(trace_plans) == 1
    assert trace_plans[0].scope == "root"
    assert trace_plans[0].source_metric == "status"

    span_plans = compile_span_filter_plans([status_leaf])
    assert len(span_plans) == 1
    assert span_plans[0].scope == "span"

    custom_attr_plans = compile_trace_filter_plans(
        [_status_filter(value, operation=operation, col_type="SPAN_ATTRIBUTE")]
    )
    assert len(custom_attr_plans) == 1
    assert custom_attr_plans[0].scope == "any"


@pytest.mark.unit
def test_trace_status_ok_and_stacked_attribute_match_query_checks_root_only() -> None:
    status_only_builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter(["OK"], operation="in")],
        page_size=25,
    )
    seed_sql, _ = status_only_builder.build_filter_seed_page(
        slice_start=START_4M,
        slice_end=END,
        limit=50,
    )
    assert "parent_span_id IS NULL OR parent_span_id = ''" in seed_sql

    match_sql, match_params = status_only_builder.build_filter_match_query(
        ["trace-error-with-ok-child"]
    )
    assert "argMaxIf(tuple(latest_column_value_0)" in match_sql
    assert "countIf(lowerUTF8(toString(latest_column_value_0))" not in match_sql
    assert "lowerUTF8(toString(latest_column_value_0)) IN" in match_sql
    assert match_params["latest_filter_param_0"] == ("ok",)

    stacked_builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[
            _time_filter(),
            _status_filter(["OK"], operation="in"),
            _attribute_filter("app.version", "2.0"),
        ],
        page_size=25,
    )
    stacked_sql, stacked_params = stacked_builder.build_filter_match_query(
        ["trace-error-with-ok-child"]
    )
    assert "argMaxIf(tuple(latest_column_value_0)" in stacked_sql
    assert "countIf(lowerUTF8(toString(latest_column_value_0))" not in stacked_sql
    assert "lowerUTF8(toString(latest_column_value_0)) IN" in stacked_sql
    assert "countIf(latest_attr_exists_1 AND" in stacked_sql
    assert stacked_params["latest_filter_param_0"] == ("ok",)
    assert stacked_params["latest_filter_key_1"] == "app.version"


@pytest.mark.unit
def test_trace_status_error_retains_global_anchor_and_coordinate_regime() -> None:
    error_only = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter("ERROR")],
        page_size=25,
    )
    anchor_plan = error_only._selective_error_status_anchor_plan()
    assert anchor_plan is not None
    assert anchor_plan.scope == "root"
    assert (
        anchor_plan.raw_witness_predicate
        == "status IN %(trace_error_status_anchor_values_0)s"
    )
    assert error_only.allow_filter_anchor_probe_for_initial_continuation() is True
    assert (
        error_only.recommended_filter_candidate_witness_fallback_classify_batch_size()
        == 80
    )
    assert error_only.prefer_filter_candidate_witness_probe_first() is False
    probe_sql, probe_params = error_only.build_filter_candidate_witness_probe(
        [{"trace_id": "trace-error"}]
    )
    assert "latest_column_value_0" in probe_sql
    assert probe_params["latest_filter_param_0"] == "error"

    ok_only = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter("OK")],
        page_size=25,
    )
    assert (
        ok_only.recommended_filter_candidate_witness_fallback_classify_batch_size()
        is None
    )
    assert ok_only.build_filter_candidate_witness_probe([{"trace_id": "trace-ok"}]) == (
        "",
        {},
    )

    error_and_attr = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[
            _time_filter(),
            _status_filter("ERROR"),
            _attribute_filter("app.version", "2.0"),
        ],
        page_size=25,
    )
    assert error_and_attr._selective_error_status_anchor_plan() is not None
    assert error_and_attr._attribute_coordinate_replay_regime() == ""
    assert error_and_attr.allow_filter_anchor_probe_for_initial_continuation() is True


@pytest.mark.unit
def test_clickhouse_filter_builder_restricts_status_to_root_in_trace_mode_only() -> (
    None
):
    status_leaf = _status_filter("OK")

    trace_where, _ = ClickHouseFilterBuilder(
        query_mode=ClickHouseFilterBuilder.QUERY_MODE_TRACE
    ).translate([status_leaf])
    assert "(parent_span_id IS NULL OR parent_span_id = '')" in trace_where

    span_where, _ = ClickHouseFilterBuilder(
        query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN
    ).translate([status_leaf])
    assert "parent_span_id" not in span_where


@pytest.mark.unit
def test_exact_graph_predicates_restrict_status_to_root_in_trace_mode_only() -> None:
    for col_type in ("SYSTEM_METRIC", "NORMAL", ""):
        trace_plan = compile_exact_graph_row_predicates(
            [_status_filter("OK", col_type=col_type)],
            project_id=PROJECT_ID,
            observe_type="trace",
        )
        assert len(trace_plan.predicates) == 2
        assert (
            "(parent_span_id IS NULL OR parent_span_id = '')"
            in trace_plan.predicates[0]
        )
        assert trace_plan.predicates[1] == TRACE_ERROR_STATUS_PREDICATE
        assert trace_plan.match_condition_groups == (((0, True),), ((1, False),))

    error_plan = compile_exact_graph_row_predicates(
        [_status_filter("ERROR")],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert len(error_plan.predicates) == 2
    assert "(parent_span_id IS NULL OR parent_span_id = '')" in error_plan.predicates[0]
    assert error_plan.predicates[1] == TRACE_ERROR_STATUS_PREDICATE
    assert error_plan.match_condition_groups == (((0, True), (1, True)),)

    span_plan = compile_exact_graph_row_predicates(
        [_status_filter("OK")],
        project_id=PROJECT_ID,
        observe_type="span",
    )
    assert len(span_plan.predicates) == 1
    assert "parent_span_id" not in span_plan.predicates[0]

    custom_attr_plan = compile_exact_graph_row_predicates(
        [_status_filter("OK", col_type="SPAN_ATTRIBUTE")],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert len(custom_attr_plan.predicates) == 1
    assert "parent_span_id" not in custom_attr_plan.predicates[0]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("filter_op", "filter_value", "expected"),
    [
        ("equals", "ERROR", True),
        ("equals", "error", True),
        ("is", "ERROR", True),
        ("equals", "OK", False),
        ("not_equals", "ERROR", False),
        ("is_not", "ERROR", False),
        ("not_equals", "OK", True),
        ("in", ["ERROR"], True),
        ("in", ["OK", "error"], True),
        ("in", ["OK", "UNSET"], False),
        ("in", [], False),
        ("not_in", ["ERROR"], False),
        ("not_in", ["ERROR", "UNSET"], False),
        ("not_in", ["OK", "UNSET"], True),
        ("not_in", [], True),
        ("contains", "err", True),
        ("contains", "ok", False),
        ("not_contains", "err", False),
        ("not_contains", "ok", True),
        ("starts_with", "err", True),
        ("ends_with", "or", True),
        ("is_null", None, False),
        ("is_not_null", None, True),
    ],
)
def test_trace_status_filter_matches_error_operator_matrix(
    filter_op: str,
    filter_value: object,
    expected: bool,
) -> None:
    assert trace_status_filter_matches_error(filter_op, filter_value) is expected


def _eval_trace_status_predicate(
    spans: list[tuple[str | None, str | None]],
    *,
    operation: str,
    value: object,
) -> bool:
    """Evaluate compiled effective trace status semantics on ``(parent_id, status)``."""
    root_statuses = [
        status for parent_id, status in spans if parent_id is None or parent_id == ""
    ]
    assert len(root_statuses) == 1
    root_status = root_statuses[0]
    has_error = any((status or "").upper() == "ERROR" for _, status in spans)

    def _matches(candidate: str | None) -> bool:
        if operation == "is_null":
            return candidate is None or candidate == ""
        if operation == "is_not_null":
            return candidate is not None and candidate != ""
        if candidate is None:
            return False
        lowered = candidate.lower()
        if operation in ("equals", "is"):
            return lowered == str(value).lower()
        if operation in ("not_equals", "is_not"):
            return lowered != str(value).lower()
        if operation == "in":
            assert isinstance(value, list)
            return lowered in [str(item).lower() for item in value]
        if operation == "not_in":
            assert isinstance(value, list)
            return lowered not in [str(item).lower() for item in value]
        raise AssertionError(f"unexpected op {operation!r}")

    effective = "ERROR" if has_error else root_status
    effective_result = _matches(effective)

    # Confirm the boolean equivalence used by ClickHouseFilterBuilder and
    # compile_exact_graph_row_predicates agrees on every trace topology.
    root_matches = _matches(root_status)
    if trace_status_filter_matches_error(operation, value):
        algebra_result = root_matches or has_error
    else:
        algebra_result = root_matches and not has_error
    assert algebra_result is effective_result
    return effective_result


@pytest.mark.unit
@pytest.mark.parametrize(
    ("spans", "operation", "value", "expected"),
    [
        # OK root + ERROR child span: effective status is ERROR.
        ([(None, "OK"), ("root", "ERROR")], "equals", "ERROR", True),
        ([(None, "OK"), ("root", "ERROR")], "equals", "error", True),
        ([(None, "OK"), ("root", "ERROR")], "in", ["ERROR"], True),
        ([(None, "OK"), ("root", "ERROR")], "not_equals", "ERROR", False),
        ([(None, "OK"), ("root", "ERROR")], "not_in", ["ERROR"], False),
        ([(None, "OK"), ("root", "ERROR")], "not_in", ["ERROR", "UNSET"], False),
        ([(None, "OK"), ("root", "ERROR")], "equals", "OK", False),
        ([(None, "OK"), ("root", "ERROR")], "in", ["OK"], False),
        ([(None, "OK"), ("root", "ERROR")], "not_equals", "OK", True),
        # UNSET root + ERROR tool child span (common OTel agent trace shape).
        ([(None, "UNSET"), ("root", "ERROR")], "equals", "ERROR", True),
        ([(None, "UNSET"), ("root", "ERROR")], "not_equals", "ERROR", False),
        ([(None, "UNSET"), ("root", "ERROR")], "equals", "UNSET", False),
        ([(None, "UNSET"), ("root", "ERROR")], "equals", "OK", False),
        # OK root + OK child spans: effective status is OK.
        ([(None, "OK"), ("root", "OK")], "equals", "OK", True),
        ([(None, "OK"), ("root", "OK")], "in", ["OK"], True),
        ([(None, "OK"), ("root", "OK")], "not_equals", "ERROR", True),
        ([(None, "OK"), ("root", "OK")], "not_in", ["ERROR", "UNSET"], True),
        ([(None, "OK"), ("root", "OK")], "equals", "ERROR", False),
        # ERROR root + OK child span: effective status stays ERROR.
        ([(None, "ERROR"), ("root", "OK")], "equals", "ERROR", True),
        ([(None, "ERROR"), ("root", "OK")], "equals", "OK", False),
        ([(None, "ERROR"), ("root", "OK")], "in", ["OK"], False),
        ([(None, "ERROR"), ("root", "OK")], "not_equals", "ERROR", False),
        # UNSET root + OK child span (no errors): keeps root status UNSET.
        ([(None, "UNSET"), ("root", "OK")], "equals", "UNSET", True),
        ([(None, "UNSET"), ("root", "OK")], "equals", "OK", False),
        ([(None, "UNSET"), ("root", "OK")], "equals", "ERROR", False),
        ([(None, "UNSET"), ("root", "OK")], "not_equals", "ERROR", True),
    ],
)
def test_effective_trace_status_semantics_across_topologies(
    spans: list[tuple[str | None, str | None]],
    operation: str,
    value: object,
    expected: bool,
) -> None:
    actual = _eval_trace_status_predicate(spans, operation=operation, value=value)
    assert actual is expected

    leaf = _status_filter(value, operation=operation)
    plan = compile_exact_graph_row_predicates(
        [leaf],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert len(plan.predicates) == 2
    assert plan.predicates[1] == TRACE_ERROR_STATUS_PREDICATE
    terms = match_condition_terms(plan.match_condition_groups, "graph_match_")
    if trace_status_filter_matches_error(operation, value):
        assert terms == ("(graph_match_0 = 1 OR graph_match_1 = 1)",)
    else:
        assert terms == ("graph_match_0 = 1", "graph_match_1 = 0")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("operation", "value", "expect_or"),
    [
        ("equals", "ERROR", True),
        ("in", ["ERROR"], True),
        ("not_equals", "ERROR", False),
        ("not_in", ["ERROR", "UNSET"], False),
        ("equals", "OK", False),
        ("not_equals", "OK", True),
    ],
)
def test_trace_status_child_error_sql_across_builders(
    operation: str,
    value: object,
    expect_or: bool,
) -> None:
    leaf = _status_filter(value, operation=operation)

    # 1. Bounded trace-list seeds push pure-SQL live-error filtering so
    #    Status = ERROR seeds directly from idx_status without unfiltered
    #    root scanning, Status = OK/!= ERROR excludes live error traces, and
    #    broad filters defer status to the exact latest-state classifier.
    v2_builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), leaf],
        page_size=25,
    )
    seed_sql, seed_params = v2_builder.build_filter_seed_page(
        slice_start=START_4M,
        slice_end=END,
        limit=50,
    )
    ordered_seed_sql, ordered_seed_params = v2_builder.build_filter_ordered_seed_page(
        slice_start=START_4M,
        slice_end=END,
        limit=50,
    )
    assert "parent_span_id IS NULL OR parent_span_id = ''" in seed_sql
    assert "parent_span_id IS NULL OR parent_span_id = ''" in ordered_seed_sql
    if expect_or:
        assert "lowerUTF8(toString(status))" not in seed_sql
        assert "lowerUTF8(toString(status))" not in ordered_seed_sql
        if operation in ("equals", "in") and value in ("ERROR", ["ERROR"]):
            assert "AND trace_id IN (" in seed_sql
            assert "AND trace_id IN (" in ordered_seed_sql
            assert "status IN %(filter_live_error_status_values)s" in ordered_seed_sql
            assert "argMax(is_deleted, _version)" in ordered_seed_sql
            assert "argMax(status, _version)" in ordered_seed_sql
            assert ordered_seed_params["filter_live_error_status_values"] == (
                "ERROR",
                "Error",
                "error",
            )
            assert "filter_live_error_start_us" in seed_params
            assert "filter_live_error_start_us" in ordered_seed_params
            live_err_block = ordered_seed_sql.split("AND trace_id IN (", 1)[1].split(
                ") AS live_error_candidate_spans", 1
            )[0]
            assert "filter_slice_end_us" not in live_err_block
            assert "end_date" not in live_err_block
            window_width = END - START_30D
            assert v2_builder.recommended_filter_initial_slice_width() == window_width
            assert v2_builder.recommended_filter_max_slice_width() == window_width
    else:
        assert "AND trace_id NOT IN (" in seed_sql
        assert "AND trace_id NOT IN (" in ordered_seed_sql
        assert "status IN %(filter_live_error_status_values)s" in ordered_seed_sql
        assert "argMax(is_deleted, _version)" in ordered_seed_sql
        assert "argMax(status, _version)" in ordered_seed_sql
        assert ordered_seed_params["filter_live_error_status_values"] == (
            "ERROR",
            "Error",
            "error",
        )
        live_err_block = ordered_seed_sql.split("AND trace_id NOT IN (", 1)[1].split(
            ") AS live_error_candidate_spans", 1
        )[0]
        assert "filter_slice_end_us" not in live_err_block
        assert "end_date" not in live_err_block

    # 2. Classifier computes effective trace status across all live spans of
    #    each candidate trace (and does not prune child versions to the window).
    match_sql, _ = v2_builder.build_filter_match_query(["trace-ok-root-error-child"])
    assert (
        "if(countIf(upperUTF8(toString(ifNull(latest_column_value_0, ''))) = 'ERROR')"
        " > 0, 'ERROR', argMaxIf(tuple(latest_column_value_0)"
    ) in match_sql

    v1_builder = TraceListQueryBuilder(
        project_id=PROJECT_ID,
        filters=[_time_filter(), leaf],
        page_size=25,
    )
    v1_match_sql, v1_match_params = v1_builder.build_filter_match_query(
        ["trace-ok-root-error-child"]
    )
    assert "candidate_witness_start_date_us" not in v1_match_params
    assert (
        "upperUTF8(toString(ifNull(latest_column_value_0, ''))) = 'ERROR'"
        in v1_match_sql
    )

    # 3. Direct ClickHouseFilterBuilder (v1 and v2) enforces effective status
    #    in trace mode across normal, root_row_metrics, version-scoped, and
    #    multi-project org scopes using idx_status-seeded live error resolution.
    for builder_cls in (ClickHouseFilterBuilder, ClickHouseFilterBuilderV2):
        trace_builder = builder_cls(query_mode=builder_cls.QUERY_MODE_TRACE)
        trace_where, trace_params = trace_builder.translate([leaf])
        assert "(parent_span_id IS NULL OR parent_span_id = '')" in trace_where
        assert TRACE_ERROR_STATUS_PREDICATE in trace_where
        assert TRACE_ERROR_STATUS_IN_SQL in trace_where
        assert len(trace_params) == 1
        if expect_or:
            assert " OR trace_id IN (" in trace_where
        else:
            assert " AND trace_id NOT IN (" in trace_where

        root_row_builder = builder_cls(
            query_mode=builder_cls.QUERY_MODE_TRACE,
            root_row_metrics=True,
        )
        root_row_where, _ = root_row_builder.translate([leaf])
        assert TRACE_ERROR_STATUS_PREDICATE in root_row_where
        if expect_or:
            assert " OR trace_id IN (" in root_row_where
        else:
            assert " AND trace_id NOT IN (" in root_row_where

        version_builder = builder_cls(
            query_mode=builder_cls.QUERY_MODE_TRACE,
            span_version_scope=True,
        )
        version_where, version_params = version_builder.translate([leaf])
        assert "latest_project_version_id = %(project_version_id)s" in version_where
        assert TRACE_ERROR_STATUS_IN_SQL in version_where
        assert TRACE_ERROR_STATUS_PREDICATE in version_where
        assert len(version_params) == 1
        if expect_or:
            assert " OR trace_id IN (" in version_where
        else:
            assert " AND trace_id NOT IN (" in version_where

        org_builder = builder_cls(
            query_mode=builder_cls.QUERY_MODE_TRACE,
            project_ids=[PROJECT_ID],
        )
        org_where, _ = org_builder.translate([leaf])
        assert "(project_id, trace_id)" in org_where
        if expect_or:
            assert " OR (project_id, trace_id) IN (" in org_where
        else:
            assert " AND (project_id, trace_id) NOT IN (" in org_where


@pytest.mark.unit
def test_v2_project_version_guards_child_error_status_in_classifier() -> None:
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        project_version_id="55555555-5555-4555-8555-555555555555",
        filters=[_time_filter(), _status_filter("ERROR")],
        page_size=25,
    )
    match_sql, params = builder.build_filter_match_query(["trace-versioned"])
    assert params["project_version_id"] == "55555555-5555-4555-8555-555555555555"
    assert (
        "countIf(_latest_root_project_version = %(project_version_id)s "
        "AND upperUTF8(toString(ifNull(latest_column_value_0, ''))) = 'ERROR') > 0"
    ) in match_sql

    seed_sql, seed_params = builder.build_filter_ordered_seed_page(
        slice_start=START_4M,
        slice_end=END,
        limit=50,
    )
    assert seed_params["project_version_id"] == "55555555-5555-4555-8555-555555555555"
    assert (
        "argMax(tuple(project_version_id), _version).1 AS latest_project_version_id"
        in seed_sql
    )
    assert "latest_project_version_id = %(project_version_id)s" in seed_sql


@pytest.mark.unit
@pytest.mark.parametrize(
    "saved_filter",
    [
        {
            "column_id": "status",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "ERROR",
            },
        },
        {
            "column_id": "status",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "ERROR",
            },
        },
        {
            "column_id": "status",
            "filter_config": {
                "col_type": "NORMAL",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["ERROR"],
            },
        },
        {
            "column_id": "status",
            "filter_config": {
                "filter_type": "string",
                "filter_op": "is",
                "filter_value": "ERROR",
            },
        },
        {
            "columnId": "status",
            "filterConfig": {
                "filterType": "text",
                "filterOp": "equals",
                "filterValue": "ERROR",
            },
        },
    ],
)
def test_saved_view_errors_only_filters_match_child_errors(
    saved_filter: dict[str, object],
) -> None:
    plans = compile_trace_filter_plans([saved_filter])
    assert len(plans) == 1
    assert plans[0].scope == "root"
    assert plans[0].source_metric == "status"

    builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), saved_filter],
        page_size=25,
    )
    anchor_plan = builder._selective_error_status_anchor_plan()
    assert anchor_plan is not None
    assert (
        anchor_plan.raw_witness_predicate
        == "status IN %(trace_error_status_anchor_values_0)s"
    )
    seed_sql, seed_params = builder.build_filter_ordered_seed_page(
        slice_start=START_4M,
        slice_end=END,
        limit=50,
    )
    assert "lowerUTF8(toString(status))" not in seed_sql
    assert "AND trace_id IN (" in seed_sql
    assert "status IN %(filter_live_error_status_values)s" in seed_sql
    assert seed_params["filter_live_error_status_values"] == (
        "ERROR",
        "Error",
        "error",
    )
    match_sql, _ = builder.build_filter_match_query(["trace-saved-view-error"])
    assert (
        "if(countIf(upperUTF8(toString(ifNull(latest_column_value_0, ''))) = 'ERROR')"
        " > 0, 'ERROR', argMaxIf(tuple(latest_column_value_0)"
    ) in match_sql

    trace_where, _ = ClickHouseFilterBuilder(
        query_mode=ClickHouseFilterBuilder.QUERY_MODE_TRACE
    ).translate([saved_filter])
    assert " OR trace_id IN (" in trace_where
    assert TRACE_ERROR_STATUS_PREDICATE in trace_where

    graph_plan = compile_exact_graph_row_predicates(
        [saved_filter],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert graph_plan.match_condition_groups == (((0, True), (1, True)),)


@pytest.mark.unit
def test_root_only_system_metrics_stay_strictly_root_for_non_status_columns() -> None:
    assert "status" in ClickHouseFilterBuilder.ROOT_ONLY_SYSTEM_METRICS
    for metric in ("cost", "total_tokens", "latency_ms", "name"):
        assert metric in ClickHouseFilterBuilder.ROOT_ONLY_SYSTEM_METRICS

    cost_filter = {
        "column_id": "cost",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": 0.5,
        },
    }
    plans = compile_trace_filter_plans([cost_filter])
    assert len(plans) == 1
    assert plans[0].scope == "root"
    assert plans[0].source_metric is None

    builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_time_filter(), cost_filter],
        page_size=25,
    )
    seed_sql, _ = builder.build_filter_seed_page(
        slice_start=START_4M,
        slice_end=END,
        limit=50,
    )
    assert "cost > %(latest_filter_param_0)s" in seed_sql
    match_sql, _ = builder.build_filter_match_query(["trace-cost"])
    assert "if(countIf(" not in match_sql
    assert "argMaxIf(tuple(latest_column_value_0)" in match_sql

    trace_where, _ = ClickHouseFilterBuilder(
        query_mode=ClickHouseFilterBuilder.QUERY_MODE_TRACE
    ).translate([cost_filter])
    assert "(parent_span_id IS NULL OR parent_span_id = '')" in trace_where
    assert TRACE_ERROR_STATUS_PREDICATE not in trace_where

    graph_plan = compile_exact_graph_row_predicates(
        [cost_filter],
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert len(graph_plan.predicates) == 1
    assert "(parent_span_id IS NULL OR parent_span_id = '')" in graph_plan.predicates[0]
    assert graph_plan.match_condition_groups == (((0, True),),)


def _empty_graph_result() -> mock.Mock:
    return mock.Mock(
        data=[],
        columns=[
            "time_bucket",
            "avg_latency",
            "total_tokens",
            "avg_cost",
            "traffic_count",
            "prompt_tokens",
            "completion_tokens",
            "error_rate",
        ],
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status_filter", "expected_values"),
    [
        (_status_filter("ERROR"), ("ERROR", "Error", "error")),
        (_status_filter("error"), ("ERROR", "Error", "error")),
        (_status_filter("ERROR", operation="is"), ("ERROR", "Error", "error")),
        (_status_filter(["ERROR"], operation="in"), ("ERROR", "Error", "error")),
        (
            _status_filter(["ERROR", "FAILED"], operation="in"),
            ("ERROR", "Error", "FAILED", "Failed", "error", "failed"),
        ),
        (
            {
                "columnId": "status",
                "filterConfig": {
                    "filterType": "text",
                    "filterOp": "equals",
                    "filterValue": "ERROR",
                },
            },
            ("ERROR", "Error", "error"),
        ),
    ],
)
def test_raw_trace_seed_candidates_emits_indexed_status_witness_for_selective_errors(
    status_filter: dict[str, object],
    expected_values: tuple[str, ...],
) -> None:
    candidates = graph_dispatch._raw_trace_seed_candidates(
        [_time_filter(), status_filter]
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.rank == 0
    assert candidate.filter_index == 1
    assert candidate.predicate == "status IN %(graph_seed_1_status)s"
    assert candidate.params == {"graph_seed_1_status": expected_values}
    assert candidate.unbounded_end is True


@pytest.mark.unit
@pytest.mark.parametrize(
    "status_filter",
    [
        _status_filter("OK"),
        _status_filter("ERROR", operation="not_equals"),
        _status_filter(["ERROR", "OK"], operation="in"),
        _status_filter(["ERROR"], operation="not_in"),
        _status_filter("err", operation="contains"),
        _status_filter(None, operation="is_null"),
        _status_filter([], operation="in"),
    ],
)
def test_raw_trace_seed_candidates_skips_non_selective_or_negative_status_filters(
    status_filter: dict[str, object],
) -> None:
    candidates = graph_dispatch._raw_trace_seed_candidates(
        [_time_filter(), status_filter]
    )
    assert candidates == []


@pytest.mark.unit
def test_raw_trace_seed_candidates_keeps_span_attribute_status_on_attr_lane() -> None:
    candidates = graph_dispatch._raw_trace_seed_candidates(
        [_time_filter(), _status_filter("ERROR", col_type="SPAN_ATTRIBUTE")]
    )
    assert len(candidates) == 1
    assert "status IN %(graph_seed_" not in candidates[0].predicate
    assert "attrs_string" in candidates[0].predicate


@pytest.mark.unit
def test_trace_status_graph_uses_compact_live_error_subquery_without_full_version_scan(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        graph_dispatch.settings,
        "DASHBOARD_TRACE_REPLICA_SHARD_CLUSTER",
        "",
    )

    # 1. Trace Status = ERROR stays on the raw scalar scan (no full-window
    #    graph_latest_row version collapse), restricts outer traces via the
    #    compact idx_status-seeded live-error subquery with no <= end_date cap,
    #    and skips redundant raw status seeding.
    error_analytics = mock.Mock()
    error_analytics.execute_ch_query.side_effect = [
        mock.Mock(data=[{"rows": 120_000, "marks": 32}], columns=[]),
        _empty_graph_result(),
    ]
    graph_dispatch._fetch_direct_raw_system_metric_graph(
        analytics=error_analytics,
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter("ERROR")],
        interval="day",
        metric_id="traffic",
        observe_type="trace",
        timeout_ms=30_000,
    )
    assert error_analytics.execute_ch_query.call_count == 2
    probe_call, graph_call = error_analytics.execute_ch_query.call_args_list
    assert "EXPLAIN ESTIMATE" in probe_call.args[0]
    assert "status IN %(graph_seed_1_status)s" in probe_call.args[0]
    assert "graph_seed_end_date" not in probe_call.args[0]
    assert probe_call.args[1]["graph_seed_1_status"] == ("ERROR", "Error", "error")
    error_sql, error_params = graph_call.args
    assert "AS graph_raw_spans" in error_sql
    assert "WHERE tupleElement(graph_latest_row," not in error_sql
    assert "AND trace_id IN (" in error_sql
    assert "status IN %(graph_live_error_status_values)s" in error_sql
    assert "status IN %(graph_seed_1_status)s" not in error_sql
    assert "argMax(is_deleted, _version) AS latest_is_deleted" in error_sql
    assert "argMax(status, _version) AS latest_status" in error_sql
    assert "upperUTF8(toString(ifNull(latest_status, ''))) = 'ERROR'" in error_sql
    assert error_params["graph_live_error_status_values"] == (
        "ERROR",
        "Error",
        "error",
    )
    live_err_sub = error_sql.split("AND trace_id IN (", 1)[1].split(
        ") AS graph_live_error_candidate_spans", 1
    )[0]
    assert "graph_witness_end_date" not in live_err_sub
    assert "end_date" not in live_err_sub
    assert "(graph_match_0 = 1 OR graph_match_1 = 1)" in error_sql
    assert "FINAL" not in error_sql.upper()

    # 2. Trace Status = OK stays on the raw scalar scan (never collapses
    #    non-error spans) and excludes live ERROR traces via NOT IN.
    ok_analytics = mock.Mock()
    ok_analytics.execute_ch_query.return_value = _empty_graph_result()
    graph_dispatch._fetch_direct_raw_system_metric_graph(
        analytics=ok_analytics,
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter("OK")],
        interval="day",
        metric_id="traffic",
        observe_type="trace",
        timeout_ms=30_000,
    )
    assert ok_analytics.execute_ch_query.call_count == 1
    ok_sql, ok_params = ok_analytics.execute_ch_query.call_args.args
    assert "AS graph_raw_spans" in ok_sql
    assert "WHERE tupleElement(graph_latest_row," not in ok_sql
    assert "AND trace_id NOT IN (" in ok_sql
    assert "status IN %(graph_live_error_status_values)s" in ok_sql
    assert "argMax(is_deleted, _version) AS latest_is_deleted" in ok_sql
    assert ok_params["graph_live_error_status_values"] == ("ERROR", "Error", "error")
    ok_live_err_sub = ok_sql.split("AND trace_id NOT IN (", 1)[1].split(
        ") AS graph_live_error_candidate_spans", 1
    )[0]
    assert "graph_witness_end_date" not in ok_live_err_sub
    assert "end_date" not in ok_live_err_sub
    assert "HAVING graph_match_0 = 1" in ok_sql
    assert "AND graph_match_1 = 0" in ok_sql

    # 3. Broad error-matching status filter (Status IN [ERROR, OK]) stays on
    #    the raw scan and checks live error trace membership in HAVING.
    broad_analytics = mock.Mock()
    broad_analytics.execute_ch_query.return_value = _empty_graph_result()
    graph_dispatch._fetch_direct_raw_system_metric_graph(
        analytics=broad_analytics,
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter(["ERROR", "OK"], operation="in")],
        interval="day",
        metric_id="latency",
        observe_type="trace",
        timeout_ms=30_000,
    )
    assert broad_analytics.execute_ch_query.call_count == 1
    broad_sql = broad_analytics.execute_ch_query.call_args.args[0]
    assert "AS graph_raw_spans" in broad_sql
    assert "WHERE tupleElement(graph_latest_row," not in broad_sql
    assert "OR trace_id IN (" in broad_sql
    assert "status IN %(graph_live_error_status_values)s" in broad_sql

    # 4. Cost graphs retain resolve_span_versions=True while still pruning
    #    Status = ERROR candidates through live_error_trace_ids.
    cost_analytics = mock.Mock()
    cost_analytics.execute_ch_query.side_effect = [
        mock.Mock(data=[{"rows": 120_000, "marks": 32}], columns=[]),
        _empty_graph_result(),
    ]
    graph_dispatch._fetch_direct_raw_system_metric_graph(
        analytics=cost_analytics,
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter("ERROR")],
        interval="day",
        metric_id="cost",
        observe_type="trace",
        timeout_ms=30_000,
    )
    assert cost_analytics.execute_ch_query.call_count == 2
    cost_sql = cost_analytics.execute_ch_query.call_args_list[1].args[0]
    assert "WHERE tupleElement(graph_latest_row," in cost_sql
    assert "AND trace_id IN (" in cost_sql
    assert "status IN %(graph_live_error_status_values)s" in cost_sql
    assert "status IN %(graph_seed_1_status)s" not in cost_sql

    # 5. Non-status non-cost trace graphs and span-mode status graphs keep the
    #    raw append-only lane unchanged without any live-error subquery.
    model_filter = {
        "column_id": "model",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "gpt-4",
        },
    }
    model_analytics = mock.Mock()
    model_analytics.execute_ch_query.return_value = _empty_graph_result()
    graph_dispatch._fetch_direct_raw_system_metric_graph(
        analytics=model_analytics,
        project_id=PROJECT_ID,
        filters=[_time_filter(), model_filter],
        interval="day",
        metric_id="traffic",
        observe_type="trace",
        timeout_ms=30_000,
    )
    assert model_analytics.execute_ch_query.call_count == 1
    assert "argMax(" not in model_analytics.execute_ch_query.call_args.args[0]

    span_analytics = mock.Mock()
    span_analytics.execute_ch_query.return_value = _empty_graph_result()
    graph_dispatch._fetch_direct_raw_system_metric_graph(
        analytics=span_analytics,
        project_id=PROJECT_ID,
        filters=[_time_filter(), _status_filter("ERROR")],
        interval="day",
        metric_id="traffic",
        observe_type="span",
        timeout_ms=30_000,
    )
    assert span_analytics.execute_ch_query.call_count == 1
    span_sql = span_analytics.execute_ch_query.call_args.args[0]
    assert "argMax(" not in span_sql
    assert "status IN %(graph_seed_" not in span_sql
    assert "graph_live_error_status_values" not in span_sql


@pytest.mark.unit
def test_org_scoped_trace_list_live_error_seed_correlates_project_and_trace() -> None:
    builder = TraceListQueryBuilderV2(
        project_ids=[PROJECT_ID, "22222222-2222-4222-8222-222222222222"],
        filters=[_time_filter(), _status_filter("ERROR")],
        page_size=25,
    )
    seed_sql, seed_params = builder.build_filter_ordered_seed_page(
        slice_start=START_4M,
        slice_end=END,
        limit=50,
    )
    assert "AND (project_id, trace_id) IN (" in seed_sql
    assert "SELECT DISTINCT project_id, trace_id" in seed_sql
    assert "status IN %(filter_live_error_status_values)s" in seed_sql
    assert seed_params["filter_live_error_status_values"] == (
        "ERROR",
        "Error",
        "error",
    )
    live_err_block = seed_sql.split("AND (project_id, trace_id) IN (", 1)[1].split(
        ") AS live_error_candidate_spans", 1
    )[0]
    assert "filter_slice_end_us" not in live_err_block


@pytest.mark.unit
@pytest.mark.parametrize(
    ("operation", "value", "expect_or"),
    [
        ("equals", "ERROR", True),
        ("equals", "OK", False),
        ("not_equals", "ERROR", False),
    ],
)
def test_direct_filter_builder_org_version_correlation_and_unbounded_live_error_end(
    operation: str,
    value: object,
    expect_or: bool,
) -> None:
    leaf = _status_filter(value, operation=operation)
    expected_op = (
        "OR (project_id, trace_id) IN ("
        if expect_or
        else "AND (project_id, trace_id) NOT IN ("
    )
    root_corr = "(project_id, trace_id) IN (SELECT project_id, trace_id FROM ("
    for builder_cls, expected_col in (
        (ClickHouseFilterBuilder, "created_at"),
        (ClickHouseFilterBuilderV2, "start_time"),
    ):
        expected_bound = (
            f"{expected_col} >= toStartOfHour(%(start_date)s - INTERVAL 1 DAY)"
        )
        # 1. Org-scoped + span_version_scope correlates both root and error
        #    branches on (project_id, trace_id), never bare trace_id.
        org_ver_builder = builder_cls(
            query_mode=builder_cls.QUERY_MODE_TRACE,
            project_ids=[PROJECT_ID, OLD_STRADDLER_UUID],
            span_version_scope=True,
            span_date_scope=True,
        )
        org_ver_where, _ = org_ver_builder.translate([leaf])
        assert root_corr in org_ver_where
        assert f" {expected_op}SELECT project_id, trace_id FROM (" in org_ver_where
        assert " trace_id IN (" not in org_ver_where
        assert " trace_id NOT IN (" not in org_ver_where
        err_branch = org_ver_where.split(expected_op, 1)[1]
        assert expected_bound in err_branch
        assert "end_date" not in err_branch

        # 2. Direct non-version live-error branch also floors the lower bound
        #    and omits any end_date upper cap in both v1 and v2.
        dated_builder = builder_cls(
            query_mode=builder_cls.QUERY_MODE_TRACE,
            project_id=PROJECT_ID,
            span_date_scope=True,
        )
        dated_where, _ = dated_builder.translate([leaf])
        split_marker = " OR trace_id IN (" if expect_or else " AND trace_id NOT IN ("
        dated_err_branch = dated_where.split(split_marker, 1)[1]
        assert expected_bound in dated_err_branch
        assert "end_date" not in dated_err_branch


@pytest.mark.unit
def test_direct_filter_builder_status_empty_in_and_inline_error_literals() -> None:
    for builder_cls in (ClickHouseFilterBuilder, ClickHouseFilterBuilderV2):
        for filter_op, expected_sql in (("in", "0 = 1"), ("not_in", "1 = 1")):
            for empty_value in ([], ()):
                builder = builder_cls(query_mode=builder_cls.QUERY_MODE_TRACE)
                leaf = _status_filter(empty_value, operation=filter_op)
                where, params = builder.translate([leaf])
                assert expected_sql in where
                assert "IN %(" not in where
                assert "IN ()" not in where
                assert "trace_id" not in where
                assert params == {}

        for span_version_scope in (False, True):
            multi_builder = builder_cls(
                query_mode=builder_cls.QUERY_MODE_TRACE,
                span_version_scope=span_version_scope,
            )
            multi_where, multi_params = multi_builder.translate(
                [
                    {
                        "column_id": "model",
                        "filter_config": {
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": "gpt-4",
                            "col_type": "SYSTEM_METRIC",
                        },
                    },
                    _status_filter("ERROR"),
                ]
            )
            assert "AND" in multi_where
            assert TRACE_ERROR_STATUS_IN_SQL in multi_where
            assert len(multi_params) == 2


# ---------------------------------------------------------------------------
# TH-16841: Session filter translates external names, overlays, and remaps
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_resolve_session_filter_values_noop_without_native_session_filter(
    monkeypatch,
) -> None:
    analytics = mock.Mock()
    analytics.execute_ch_query.side_effect = AssertionError(
        "ClickHouse must not run when no native session filter is present"
    )
    monkeypatch.setattr(
        TraceSessionOverlay,
        "objects",
        mock.Mock(
            filter=mock.Mock(
                side_effect=AssertionError(
                    "PostgreSQL must not run when no native session filter is present"
                )
            )
        ),
    )

    filters = [
        _time_filter(),
        _status_filter("OK"),
        _session_filter(None, operation="is_null"),
        _session_filter(None, operation="is_not_null"),
        _session_filter(["sess-attr"], col_type="SPAN_ATTRIBUTE"),
        _session_filter(
            ["sess-attr"],
            col_type="",
            property_id="custom_attribute:session",
        ),
    ]

    result = resolve_session_filter_values(
        filters,
        project_ids=[PROJECT_ID],
        analytics=analytics,
    )
    assert result == filters


@pytest.mark.unit
def test_resolve_session_filter_values_translates_external_name_to_uuid_seed(
    monkeypatch,
) -> None:
    _patch_overlay_rows(monkeypatch, [])
    captured_ch: list[tuple[str, dict, dict]] = []

    class Analytics:
        def execute_ch_query(self, query, params, **kwargs):
            captured_ch.append((query, params, kwargs))
            return QueryResult(
                [{"trace_session_id": SESSION_UUID}], 1, "clickhouse", 1.0
            )

    original_filter = _session_filter(["sess-custom-rag-1"], operation="in")
    resolved = resolve_session_filter_values(
        [original_filter],
        project_ids=[PROJECT_ID],
        analytics=Analytics(),
    )

    assert original_filter["filter_config"]["filter_value"] == ["sess-custom-rag-1"]
    assert resolved == [
        {
            "column_id": "session",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": [SESSION_UUID],
            },
        }
    ]
    assert len(captured_ch) == 1
    query, params, kwargs = captured_ch[0]
    assert "FROM trace_sessions" in query
    assert "FROM trace_session_id_remap FINAL" in query
    assert params["project_ids"] == (PROJECT_ID,)
    assert params["exact_names_lower"] == ("sess-custom-rag-1",)
    assert params["fallback_uuids"] == [
        str(deterministic_trace_session_id(PROJECT_ID, "sess-custom-rag-1"))
    ]
    assert kwargs["settings"]["optimize_move_to_prewhere_if_final"] == 0

    plans = compile_trace_filter_plans(resolved)
    assert len(plans) == 1
    assert plans[0].scope == "root"
    assert plans[0].seed_predicate == "trace_session_id IN %(latest_filter_param_0)s"
    assert plans[0].params["latest_filter_param_0"] == (SESSION_UUID,)


@pytest.mark.unit
def test_resolve_session_filter_values_expands_straddler_for_equals_and_uuid_input(
    monkeypatch,
) -> None:
    _patch_overlay_rows(monkeypatch, [])

    class StraddlerAnalytics:
        def execute_ch_query(self, _query, _params, **_kwargs):
            return QueryResult(
                [
                    {"trace_session_id": OLD_STRADDLER_UUID},
                    {"trace_session_id": NEW_STRADDLER_UUID},
                ],
                2,
                "clickhouse",
                1.0,
            )

    equals_resolved = resolve_session_filter_values(
        [_session_filter("sess-straddler", operation="equals")],
        project_ids=[PROJECT_ID],
        analytics=StraddlerAnalytics(),
    )
    assert equals_resolved[0]["filter_config"]["filter_op"] == "in"
    assert equals_resolved[0]["filter_config"]["filter_value"] == sorted(
        [OLD_STRADDLER_UUID, NEW_STRADDLER_UUID]
    )

    monkeypatch.setattr(
        TraceSessionOverlay,
        "objects",
        mock.Mock(
            filter=mock.Mock(
                side_effect=AssertionError(
                    "UUID-only exact session filter must skip PG overlay lookup"
                )
            )
        ),
    )
    uuid_resolved = resolve_session_filter_values(
        [_session_filter([OLD_STRADDLER_UUID], operation="in")],
        project_ids=[PROJECT_ID],
        analytics=StraddlerAnalytics(),
    )
    assert uuid_resolved[0]["filter_config"]["filter_op"] == "in"
    assert uuid_resolved[0]["filter_config"]["filter_value"] == sorted(
        [OLD_STRADDLER_UUID, NEW_STRADDLER_UUID]
    )


@pytest.mark.unit
def test_resolve_session_filter_values_resolves_overlay_display_name(
    monkeypatch,
) -> None:
    _patch_overlay_rows(monkeypatch, [OVERLAY_UUID])
    captured_params: list[dict] = []

    class Analytics:
        def execute_ch_query(self, _query, params, **_kwargs):
            captured_params.append(params)
            return QueryResult(
                [{"trace_session_id": OVERLAY_UUID}], 1, "clickhouse", 1.0
            )

    resolved = resolve_session_filter_values(
        [_session_filter("Renamed Checkout Session", operation="equals")],
        project_ids=[PROJECT_ID],
        analytics=Analytics(),
    )
    assert captured_params[0]["seed_uuids"] == [OVERLAY_UUID]
    assert resolved[0]["filter_config"]["filter_op"] == "equals"
    assert resolved[0]["filter_config"]["filter_value"] == OVERLAY_UUID


@pytest.mark.unit
def test_resolve_session_filter_values_handles_negation_substring_and_unmatched(
    monkeypatch,
) -> None:
    _patch_overlay_rows(monkeypatch, [])

    class MatchAnalytics:
        def execute_ch_query(self, query, _params, **_kwargs):
            assert "positionCaseInsensitiveUTF8" in query
            return QueryResult(
                [{"trace_session_id": SESSION_UUID}], 1, "clickhouse", 1.0
            )

    contains_resolved = resolve_session_filter_values(
        [_session_filter("rag", operation="contains")],
        project_ids=[PROJECT_ID],
        analytics=MatchAnalytics(),
    )
    assert contains_resolved[0]["filter_config"]["filter_op"] == "in"
    assert contains_resolved[0]["filter_config"]["filter_value"] == [SESSION_UUID]

    class EmptyAnalytics:
        def execute_ch_query(self, _query, _params, **_kwargs):
            return QueryResult([], 0, "clickhouse", 1.0)

    unmatched_positive = resolve_session_filter_values(
        [_session_filter("no-such-session", operation="contains")],
        project_ids=[PROJECT_ID],
        analytics=EmptyAnalytics(),
    )
    assert unmatched_positive[0]["filter_config"]["filter_op"] == "in"
    assert unmatched_positive[0]["filter_config"]["filter_value"] == [
        _UNMATCHED_SESSION_FILTER_UUID
    ]
    assert _UNMATCHED_SESSION_FILTER_UUID != NIL_UUID

    unmatched_negated = resolve_session_filter_values(
        [_session_filter("no-such-session", operation="not_contains")],
        project_ids=[PROJECT_ID],
        analytics=EmptyAnalytics(),
    )
    assert unmatched_negated[0]["filter_config"]["filter_op"] == "not_in"
    assert unmatched_negated[0]["filter_config"]["filter_value"] == [
        _UNMATCHED_SESSION_FILTER_UUID
    ]


@pytest.mark.unit
def test_resolve_session_filter_values_fails_closed_on_overflow_and_read_errors(
    monkeypatch,
) -> None:
    _patch_overlay_rows(monkeypatch, [])

    class OverflowAnalytics:
        def execute_ch_query(self, _query, _params, **_kwargs):
            return QueryResult(
                [
                    {"trace_session_id": SESSION_UUID},
                    {"trace_session_id": OLD_STRADDLER_UUID},
                    {"trace_session_id": NEW_STRADDLER_UUID},
                ],
                3,
                "clickhouse",
                1.0,
            )

    with pytest.raises(UnsupportedFilterShapeError):
        resolve_session_filter_values(
            [_session_filter("sess", operation="contains")],
            project_ids=[PROJECT_ID],
            analytics=OverflowAnalytics(),
            max_resolved_ids=2,
        )

    class BrokenOverlayManager:
        def filter(self, *_args, **_kwargs):
            raise DatabaseError("pg unavailable")

    fake_pg = FakePostgres(outer=True)
    monkeypatch.setattr(TraceSessionOverlay, "objects", BrokenOverlayManager())
    monkeypatch.setattr(django_db, "connection", fake_pg)
    monkeypatch.setattr(django_db.transaction, "atomic", fake_pg.atomic)

    with pytest.raises(ApplicationPostgresReadError):
        resolve_session_filter_values(
            [_session_filter(["sess-custom-rag-1"], operation="in")],
            project_ids=[PROJECT_ID],
            analytics=mock.Mock(),
        )


@pytest.mark.unit
def test_trace_and_span_views_resolve_session_name_and_preserve_public_filters(
    monkeypatch,
) -> None:
    from tracer.views import observation_span as span_view_module
    from tracer.views import trace as trace_view_module

    _patch_overlay_rows(monkeypatch, [])
    session_leaf = _session_filter(["sess-custom-rag-1"], operation="in")
    filters = [_time_filter(START_4M, END), session_leaf]

    # 1. TraceView._list_traces_of_session_clickhouse
    trace_ch_calls: list[tuple[str, dict]] = []

    def trace_fake_execute(sql, params, **_kwargs):
        trace_ch_calls.append((sql, params))
        if "FROM trace_sessions" in sql:
            return QueryResult(
                [{"trace_session_id": SESSION_UUID}], 1, "clickhouse", 1.0
            )
        return QueryResult([], 0, "clickhouse", 1.0)

    trace_analytics = mock.MagicMock(supports_per_query_read_settings=True)
    trace_analytics.execute_ch_query.side_effect = trace_fake_execute

    trace_view = trace_view_module.TraceView.__new__(trace_view_module.TraceView)
    trace_view._gm = SimpleNamespace(
        success_response=lambda payload: ("ok", payload),
        custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
    )
    org = SimpleNamespace(id="org-a")
    trace_request = SimpleNamespace(
        organization=org,
        workspace=SimpleNamespace(id="ws-a"),
        user=SimpleNamespace(id="user-a", organization=org),
        query_params={},
    )
    attested_trace_filters: list[list[dict]] = []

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
        mock.patch(
            "tracer.views.trace.applied_filter_attestation",
            side_effect=lambda **kwargs: (
                attested_trace_filters.append(kwargs["filters"])
                or {"query_applied_filter_count": 1}
            ),
        ),
    ):
        eval_config.objects.filter.return_value.select_related.return_value = []
        status_name, _payload = trace_view._list_traces_of_session_clickhouse(
            trace_request,
            project_id=PROJECT_ID,
            validated_data={
                "filters": list(filters),
                "page_number": 0,
                "page_size": 25,
            },
            analytics=trace_analytics,
            org_project_ids=None,
            org=org,
        )

    assert status_name == "ok"
    assert any("FROM trace_sessions" in sql for sql, _ in trace_ch_calls)
    span_seed_calls = [
        (sql, params)
        for sql, params in trace_ch_calls
        if "FROM trace_sessions" not in sql
    ]
    assert span_seed_calls
    assert any(
        "trace_session_id IN" in sql and (SESSION_UUID,) in params.values()
        for sql, params in span_seed_calls
    )
    assert all(
        "sess-custom-rag-1" not in str(params.values()) for _, params in span_seed_calls
    )
    assert attested_trace_filters[0][1]["filter_config"]["filter_value"] == [
        "sess-custom-rag-1"
    ]

    # 2. TraceView.get_graph_methods
    captured_trace_graph_filters: list[list[dict]] = []
    captured_trace_evidence_filters: list[list[dict]] = []

    trace_graph_analytics = mock.MagicMock()
    trace_graph_analytics.execute_ch_query.return_value = QueryResult(
        [{"trace_session_id": SESSION_UUID}], 1, "clickhouse", 1.0
    )
    project_scope = mock.MagicMock()
    project_scope.filter.return_value.first.return_value = SimpleNamespace(
        id=PROJECT_ID,
        trace_type="observe",
        organization_id="org-a",
    )
    trace_graph_request = SimpleNamespace(
        workspace=SimpleNamespace(id="ws-a"),
        validated_data={
            "project_id": PROJECT_ID,
            "filters": list(filters),
            "interval": "hour",
            "req_data_config": {"type": "SYSTEM_METRIC", "id": "latency"},
            "observe_type": "trace",
        },
        validated_query_data={"refresh": False},
    )
    trace_graph_view = trace_view_module.TraceView()
    trace_graph_view.request = trace_graph_request
    trace_graph_view._gm = SimpleNamespace(
        success_response=lambda payload: ("ok", payload),
        bad_request=lambda msg: ("bad_request", msg),
        custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
    )

    with (
        mock.patch.object(
            trace_view_module,
            "graph_action_postgres_budget",
            side_effect=lambda _deadline: nullcontext(),
        ),
        mock.patch.object(
            trace_view_module,
            "_project_queryset_for_request",
            return_value=project_scope,
        ),
        mock.patch.object(
            trace_view_module,
            "V2AnalyticsQueryService",
            return_value=trace_graph_analytics,
        ),
        mock.patch.object(
            trace_view_module,
            "fetch_system_metric_graph_ch",
            side_effect=lambda **kwargs: (
                captured_trace_graph_filters.append(kwargs["filters"])
                or {"data": [], "query_complete": True, "query_status": "complete"}
            ),
        ),
        mock.patch.object(
            trace_view_module,
            "graph_query_evidence",
            side_effect=lambda **kwargs: (
                captured_trace_evidence_filters.append(kwargs["filters"]) or {}
            ),
        ),
        mock.patch.object(
            trace_view_module,
            "enforce_exact_graph_data_contract",
            side_effect=lambda graph: graph,
        ),
        mock.patch.object(
            trace_view_module,
            "graph_payload_is_publishable",
            return_value=True,
        ),
    ):
        graph_status, _ = unwrap(trace_view_module.TraceView.get_graph_methods)(
            trace_graph_view, trace_graph_request
        )

    assert graph_status == "ok"
    resolved_session_leaf = next(
        item
        for item in captured_trace_graph_filters[0]
        if item.get("column_id") == "session"
    )
    assert resolved_session_leaf["filter_config"]["filter_value"] == [SESSION_UUID]
    evidence_session_leaf = next(
        item
        for item in captured_trace_evidence_filters[0]
        if item.get("column_id") == "session"
    )
    assert evidence_session_leaf["filter_config"]["filter_value"] == [
        "sess-custom-rag-1"
    ]

    # 3. ObservationSpanView._list_spans_clickhouse
    span_ch_calls: list[tuple[str, dict]] = []

    def span_fake_execute(sql, params, **_kwargs):
        span_ch_calls.append((sql, params))
        if "FROM trace_sessions" in sql:
            return QueryResult(
                [{"trace_session_id": SESSION_UUID}], 1, "clickhouse", 1.0
            )
        return QueryResult([], 0, "clickhouse", 1.0)

    span_analytics = mock.MagicMock(supports_per_query_read_settings=True)
    span_analytics.execute_ch_query.side_effect = span_fake_execute
    span_view = span_view_module.ObservationSpanView.__new__(
        span_view_module.ObservationSpanView
    )
    span_view._gm = SimpleNamespace(
        success_response=lambda payload: ("ok", payload),
        custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
    )
    span_view._span_list_phase = "page"

    attested_span_filters: list[list[dict]] = []
    with (
        mock.patch("tracer.views.observation_span.CustomEvalConfig") as span_eval_cfg,
        mock.patch(
            "tracer.views.observation_span.get_annotation_labels_for_project",
            return_value=[],
        ),
        mock.patch(
            "tracer.views.observation_span.applied_filter_attestation",
            side_effect=lambda **kwargs: (
                attested_span_filters.append(kwargs["filters"])
                or {"query_applied_filter_count": 1}
            ),
        ),
    ):
        span_eval_cfg.objects.filter.return_value.select_related.return_value = []
        span_status, _ = span_view._list_spans_clickhouse(
            trace_request,
            project_id=PROJECT_ID,
            validated_data={
                "filters": list(filters),
                "page_number": 0,
                "page_size": 25,
            },
            analytics=span_analytics,
            org_project_ids=None,
            org=org,
        )

    assert span_status == "ok"
    span_list_calls = [
        (sql, params)
        for sql, params in span_ch_calls
        if "FROM trace_sessions" not in sql
    ]
    assert span_list_calls
    assert any(
        "trace_session_id IN" in sql and (SESSION_UUID,) in params.values()
        for sql, params in span_list_calls
    )
    assert attested_span_filters[0][1]["filter_config"]["filter_value"] == [
        "sess-custom-rag-1"
    ]

    # 4. ObservationSpanView.get_graph_methods
    captured_span_graph_filters: list[list[dict]] = []
    captured_span_evidence_filters: list[list[dict]] = []
    span_graph_request = SimpleNamespace(
        workspace=SimpleNamespace(id="ws-a"),
        validated_data={
            "project_id": PROJECT_ID,
            "filters": list(filters),
            "property": "latency",
            "interval": "hour",
            "req_data_config": {"type": "SYSTEM_METRIC", "id": "latency"},
        },
        validated_query_data={"refresh": False},
    )
    span_graph_view = span_view_module.ObservationSpanView()
    span_graph_view.request = span_graph_request
    span_graph_view._gm = SimpleNamespace(
        success_response=lambda payload: ("ok", payload),
        bad_request=lambda msg: ("bad_request", msg),
        custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
    )

    with (
        mock.patch.object(
            span_view_module,
            "graph_action_postgres_budget",
            side_effect=lambda _deadline: nullcontext(),
        ),
        mock.patch.object(
            span_view_module,
            "_project_workspace_scope_q",
            return_value=mock.MagicMock(),
        ),
        mock.patch.object(
            span_view_module.Project.objects,
            "get",
            return_value=SimpleNamespace(
                id=PROJECT_ID,
                trace_type="observe",
                organization_id="org-a",
            ),
        ),
        mock.patch.object(
            span_view_module,
            "_get_request_organization",
            return_value=org,
        ),
        mock.patch.object(
            span_view_module,
            "V2AnalyticsQueryService",
            return_value=trace_graph_analytics,
        ),
        mock.patch.object(
            span_view_module,
            "fetch_system_metric_graph_ch",
            side_effect=lambda **kwargs: (
                captured_span_graph_filters.append(kwargs["filters"])
                or {"data": [], "query_complete": True, "query_status": "complete"}
            ),
        ),
        mock.patch.object(
            span_view_module,
            "graph_query_evidence",
            side_effect=lambda **kwargs: (
                captured_span_evidence_filters.append(kwargs["filters"]) or {}
            ),
        ),
        mock.patch.object(
            span_view_module,
            "enforce_exact_graph_data_contract",
            side_effect=lambda graph: graph,
        ),
        mock.patch.object(
            span_view_module,
            "graph_payload_is_publishable",
            return_value=True,
        ),
    ):
        span_graph_status, _ = unwrap(
            span_view_module.ObservationSpanView.get_graph_methods
        )(span_graph_view, span_graph_request)

    assert span_graph_status == "ok"
    assert captured_span_graph_filters[0][1]["filter_config"]["filter_value"] == [
        SESSION_UUID
    ]
    assert captured_span_evidence_filters[0][1]["filter_config"]["filter_value"] == [
        "sess-custom-rag-1"
    ]


@pytest.mark.unit
def test_session_filter_pg_unavailable_returns_503_on_list_and_graph_views() -> None:
    from tracer.views import observation_span as span_view_module
    from tracer.views import trace as trace_view_module

    filters = [_time_filter(START_4M, END), _session_filter(["sess-custom-rag-1"])]
    org = SimpleNamespace(id="org-a")

    trace_project_scope = mock.MagicMock()
    trace_project_scope.filter.return_value.first.return_value = SimpleNamespace(
        id=PROJECT_ID,
        trace_type="observe",
        organization_id="org-a",
    )
    list_request = SimpleNamespace(
        organization=org,
        workspace=SimpleNamespace(id="ws-a"),
        user=SimpleNamespace(id="user-a", organization=org),
        query_params={},
        validated_query_data={
            "project_id": PROJECT_ID,
            "filters": list(filters),
            "page_number": 0,
            "page_size": 25,
        },
    )
    trace_view = trace_view_module.TraceView()
    trace_view.request = list_request
    with (
        mock.patch.object(
            trace_view_module,
            "_project_queryset_for_request",
            return_value=trace_project_scope,
        ),
        mock.patch.object(
            trace_view_module,
            "_get_request_organization",
            return_value=org,
        ),
        mock.patch.object(
            trace_view_module,
            "V2AnalyticsQueryService",
            return_value=mock.MagicMock(),
        ),
        mock.patch.object(
            trace_view_module,
            "resolve_session_filter_values",
            side_effect=ApplicationPostgresReadError("pg unavailable"),
        ),
    ):
        trace_list_response = unwrap(
            trace_view_module.TraceView.list_traces_of_session
        )(trace_view, list_request)
    assert trace_list_response.status_code == 503

    span_view = span_view_module.ObservationSpanView()
    span_view.request = list_request
    with (
        mock.patch.object(
            span_view_module.Project.objects,
            "get",
            return_value=SimpleNamespace(id=PROJECT_ID),
        ),
        mock.patch.object(
            span_view_module,
            "_project_workspace_scope_q",
            return_value=mock.MagicMock(),
        ),
        mock.patch.object(
            span_view_module,
            "_get_request_organization",
            return_value=org,
        ),
        mock.patch.object(
            span_view_module,
            "V2AnalyticsQueryService",
            return_value=mock.MagicMock(),
        ),
        mock.patch.object(
            span_view_module,
            "resolve_session_filter_values",
            side_effect=ApplicationPostgresReadError("pg unavailable"),
        ),
    ):
        span_list_response = unwrap(
            span_view_module.ObservationSpanView.list_spans_observe
        )(span_view, list_request)
    assert span_list_response.status_code == 503
