"""Prototype trace list for filters the bounded reader cannot plan.

``tokens`` / ``avg_latency`` with ``col_type`` NORMAL are not latest-state
filters, so the view reads the page with ``build()``. That page carries the
root identity the content replay is keyed on.
"""

import re
import uuid
from datetime import timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.tests.test_trace_root_physical_replay import (
    NOW,
    PROJECT,
    execute,
    make_builder,
    physical_row,
)

pytestmark = pytest.mark.unit
VERSION = "22222222-2222-4222-8222-222222222222"
_PAGE_ORDER = "ORDER BY start_time DESC, trace_id DESC"
_SELECT_ITEM = re.compile(r"(?P<expression>.+?)(?:\s+AS\s+(?P<alias>\w+))?")
_HOUR_EXPRESSION = re.compile(r"toStartOfHour\((?P<column>\w+)\)")


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


@pytest.fixture(scope="module")
def engine():
    return pytest.importorskip("chdb")


def _time_filter():
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [NOW - timedelta(days=7), NOW],
        },
    }


def _normal_filter(column_id, value):
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": value,
        },
    }


# Each NORMAL leaf and the span column its compiled predicate compares.
NORMAL_FILTERS = [
    pytest.param(_normal_filter("tokens", 10), "total_tokens", id="tokens"),
    pytest.param(_normal_filter("avg_latency", 100), "latency_ms", id="avg_latency"),
]


def _root(trace_id, start_time):
    """One live root span, keyed by its CH25 ``spans`` column names."""
    return {
        "project_id": uuid.UUID(PROJECT),
        "observation_type": "chain",
        "service_name": "svc",
        "trace_id": trace_id,
        "id": f"root-{trace_id}",
        "parent_span_id": "",
        "name": "root",
        "trace_name": f"name-{trace_id}",
        "status": "OK",
        "start_time": start_time,
        "end_time": start_time + timedelta(seconds=1),
        "latency_ms": 500,
        "cost": 0.5,
        "total_tokens": 20,
        "prompt_tokens": 12,
        "completion_tokens": 8,
        "model": "model",
        "provider": "provider",
        "trace_session_id": None,
        "_version": 3,
        "is_deleted": 0,
        "input": f"input-{trace_id}",
        "output": f"output-{trace_id}",
    }


def _start_hour(value):
    return value.replace(minute=0, second=0, microsecond=0)


def _physical_key(row):
    """The replacement key a content replay addresses a root by."""
    return (
        str(row["project_id"]),
        row["observation_type"],
        row["service_name"],
        _start_hour(row["start_time"]).replace(tzinfo=None),
        row["trace_id"],
        row["id"],
    )


def _select_value(expression, row):
    """Evaluate one select-list expression the page statement may emit."""
    hour = _HOUR_EXPRESSION.fullmatch(expression)
    if hour is not None:
        return _start_hour(row[hour["column"]])
    assert re.fullmatch(r"\w+", expression), expression
    return row[expression]


class _SpansStore:
    """Answer the route's reads from root spans stored by CH25 column name.

    A page row holds exactly what the statement's select list projects, so a
    column the statement does not select is missing from the row. Content
    rows are replayed from the same roots by their physical keys.
    """

    def __init__(self, roots):
        self.roots = list(roots)
        self.page_queries = []

    def execute_ch_query(self, query, params, timeout_ms=None, settings=None):
        if "content_physical_keys" in params:
            rows = self._content(params["content_physical_keys"])
        elif "user_trace_identities" in params:
            rows = []
        elif "AS span_name" in query:
            self.page_queries.append(query)
            rows = self._page(query, params["limit"])
        elif "AS total" in query:
            rows = [{"total": len(self.roots)}]
        else:
            raise AssertionError(f"unexpected read: {query}")
        return QueryResult(
            data=rows,
            row_count=len(rows),
            backend_used="clickhouse",
            query_time_ms=1.0,
        )

    def _page(self, query, limit):
        head = re.match(r"\s*SELECT\s+(?P<items>.*?)\s+FROM spans\b", query, re.S)
        assert head is not None and _PAGE_ORDER in query
        selected = [
            _SELECT_ITEM.fullmatch(item.strip()) for item in head["items"].split(",")
        ]
        aliases = [item["alias"] or item["expression"] for item in selected]
        assert len(aliases) == len(set(aliases)), aliases
        ordered = sorted(
            self.roots,
            key=lambda row: (row["start_time"], row["trace_id"]),
            reverse=True,
        )
        return [
            {
                alias: _select_value(item["expression"], row)
                for item, alias in zip(selected, aliases, strict=True)
            }
            for row in ordered[:limit]
        ]

    def _content(self, physical_keys):
        rows = []
        for key in physical_keys:
            (root,) = [row for row in self.roots if _physical_key(row) == tuple(key)]
            rows.append(
                {
                    "project_id": str(root["project_id"]),
                    "trace_id": root["trace_id"],
                    "root_span_id": root["id"],
                    "start_time": root["start_time"],
                    "_root_observation_type": root["observation_type"],
                    "_root_service_name": root["service_name"],
                    "_root_start_hour": _start_hour(root["start_time"]),
                    "_root_version": root["_version"],
                    "input": root["input"],
                    "output": root["output"],
                    "trace_tags": [],
                    "attrs_string": {},
                    "attrs_number": {},
                    "attrs_bool": {},
                    "attributes_extra": {},
                }
            )
        return rows


def _list_traces(store, filters, *, page_number=0, page_size=25):
    from tracer.views.trace import TraceView

    view = TraceView.__new__(TraceView)
    view._gm = SimpleNamespace(
        success_response=lambda payload: ("ok", payload),
        custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
    )
    organization = SimpleNamespace(id="org-a")
    request = SimpleNamespace(
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )
    view.request = request
    with (
        mock.patch("tracer.views.trace.ProjectVersion") as versions,
        mock.patch("tracer.views.trace.CustomEvalConfig") as configs,
        mock.patch(
            "tracer.views.trace.get_annotation_labels_for_project", return_value=[]
        ),
        mock.patch(
            "tracer.views.trace._build_annotation_map_from_scores", return_value={}
        ),
    ):
        versions.objects.get.return_value = SimpleNamespace(project_id=PROJECT)
        configs.objects.filter.return_value.select_related.return_value = []
        return view._list_traces_clickhouse(
            request,
            VERSION,
            store,
            {
                "filters": [_time_filter(), *filters],
                "sort_params": [],
                "page_number": page_number,
                "page_size": page_size,
            },
        )


def _assert_legacy_page_route(filters):
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT,
        filters=[_time_filter(), *filters],
        project_version_id=VERSION,
    )
    assert builder.supports_bounded_filter_scan() is False
    assert builder.bounded_filter_degraded_error_code() is None


@pytest.mark.parametrize(("leaf", "column"), NORMAL_FILTERS)
def test_normal_filter_page_with_matching_roots_hydrates_content(leaf, column):
    _assert_legacy_page_route([leaf])
    roots = [_root(f"trace-{i}", NOW - timedelta(minutes=i)) for i in range(1, 5)]
    store = _SpansStore(roots)

    result = _list_traces(store, [leaf])

    assert result[0] == "ok", result
    (page_query,) = store.page_queries
    assert re.search(rf"\b{column} > %\(\w+\)s", page_query)
    table = result[1]["table"]
    assert [row["trace_id"] for row in table] == [f"trace-{i}" for i in range(1, 5)]
    for row in table:
        assert row["input"] == f"input-{row['trace_id']}"
        assert row["output"] == f"output-{row['trace_id']}"
    assert result[1]["metadata"]["total_rows"] == 4


@pytest.mark.parametrize(("leaf", "column"), NORMAL_FILTERS)
def test_normal_filter_page_with_no_match_is_an_empty_table(leaf, column):
    _assert_legacy_page_route([leaf])
    store = _SpansStore([])

    result = _list_traces(store, [leaf])

    assert result[0] == "ok", result
    assert result[1]["table"] == []
    assert result[1]["metadata"]["total_rows"] == 0
    (page_query,) = store.page_queries
    assert re.search(rf"\b{column} > %\(\w+\)s", page_query)
    assert "id AS root_span_id" in page_query
    assert "_version AS _root_version" in page_query


def test_normal_filter_pages_return_each_trace_once_in_page_order():
    leaf = _normal_filter("tokens", 10)
    tie = NOW - timedelta(minutes=3)
    store = _SpansStore(
        [
            _root("trace-a", NOW - timedelta(minutes=1)),
            _root("trace-c", tie),
            _root("trace-e", NOW - timedelta(minutes=4)),
            _root("trace-d", tie),
            _root("trace-b", NOW - timedelta(minutes=2)),
        ]
    )

    pages = []
    for page_number in range(3):
        result = _list_traces(store, [leaf], page_number=page_number, page_size=2)
        assert result[0] == "ok", result
        pages.append([row["trace_id"] for row in result[1]["table"]])

    assert pages == [["trace-a", "trace-b"], ["trace-d", "trace-c"], ["trace-e"]]


def test_unsupported_filter_still_returns_400_before_any_read(monkeypatch):
    from tracer.views import trace as trace_view

    unsupported = {
        "column_id": "empty_text",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": None,
        },
    }
    filters = [_time_filter(), _normal_filter("tokens", 10), unsupported]
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT, filters=filters, project_version_id=VERSION
    )
    with pytest.raises(ValueError, match="unsafe legacy filtered trace read blocked"):
        builder.build(include_root_identity=True)

    scope = mock.MagicMock()
    scope.filter.return_value.first.return_value = object()
    monkeypatch.setattr(
        trace_view, "_project_version_queryset_for_request", lambda _request: scope
    )
    analytics_service = mock.MagicMock()
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", analytics_service)
    organization = SimpleNamespace(id="org-a")
    request = SimpleNamespace(
        organization=organization,
        user=SimpleNamespace(organization=organization),
        validated_query_data={
            "project_version_id": VERSION,
            "filters": filters,
            "sort_params": [],
            "page_number": 0,
            "page_size": 25,
        },
    )
    view = trace_view.TraceView.__new__(trace_view.TraceView)
    view.request = request
    with (
        mock.patch("tracer.views.trace.ProjectVersion") as versions,
        mock.patch("tracer.views.trace.CustomEvalConfig") as configs,
        mock.patch(
            "tracer.views.trace.get_annotation_labels_for_project", return_value=[]
        ),
    ):
        versions.objects.get.return_value = SimpleNamespace(project_id=PROJECT)
        configs.objects.filter.return_value.select_related.return_value = []
        response = unwrap(trace_view.TraceView.list_traces)(view, request)

    assert response.status_code == 400
    analytics_service.return_value.execute_ch_query.assert_not_called()


@pytest.mark.parametrize(
    ("builder_cls", "adds_identity"),
    [(TraceListQueryBuilder, False), (TraceListQueryBuilderV2, True)],
)
def test_page_statement_changes_only_when_root_identity_is_requested(
    builder_cls, adds_identity
):
    def build(**kwargs):
        builder = builder_cls(
            project_id=PROJECT,
            filters=[_time_filter(), _normal_filter("tokens", 10)],
            project_version_id=VERSION,
        )
        return builder.build(**kwargs)

    default_sql, default_params = build()
    assert build(include_root_identity=False) == (default_sql, default_params)
    assert "root_span_id" not in default_sql
    identity_sql, _ = build(include_root_identity=True)
    assert ("id AS root_span_id" in identity_sql) is adds_identity
    if not adds_identity:
        assert identity_sql == default_sql


def test_root_identity_page_keys_the_content_replay_on_chdb(engine):
    builder = make_builder()
    earlier = NOW - timedelta(minutes=2)
    rows = [
        physical_row(),
        physical_row(trace_id="trace-b", id="root-b", start_time=earlier),
        physical_row(id="child", parent_span_id="root"),
    ]

    page = execute(engine, builder, rows, builder.build(include_root_identity=True))

    assert [row["trace_id"] for row in page] == ["trace", "trace-b"]
    identities = builder.content_root_identities_for_rows(page)
    content = execute(
        engine,
        builder,
        rows,
        builder.build_content_query(["trace", "trace-b"], root_identities=identities),
    )
    assert builder.content_root_rows_match(page, content)
