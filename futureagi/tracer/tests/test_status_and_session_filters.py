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
from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
    compile_exact_graph_row_predicates,
)
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
    compile_span_filter_plans,
    compile_trace_filter_plans,
)
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.services.clickhouse.v2.id_remap_sql import NIL_UUID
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
        assert len(trace_plan.predicates) == 1
        assert (
            "(parent_span_id IS NULL OR parent_span_id = '')"
            in trace_plan.predicates[0]
        )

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
