"""Prototype trace list for filters the bounded reader cannot plan.

``tokens`` / ``avg_latency`` with ``col_type`` NORMAL are not latest-state
filters, so the view reads the page with ``build()``. That page reads only the
latest version of each root, carries the root identity the content replay is
keyed on, compares root-only metric leaves on the page row itself, matches
other span leaves within the requested project version and counts the same
rows exactly.
"""

import re
import threading
import uuid
from datetime import timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.services.trajectdb.query_builders.trace_list import (
    TraceListQueryBuilder,
    TraceListQueryBuilderV2,
)
from tracer.tests.test_trace_root_physical_replay import (
    NOW,
    PROJECT,
)

pytestmark = pytest.mark.unit
VERSION = "22222222-2222-4222-8222-222222222222"
OTHER_VERSION = "33333333-3333-4333-8333-333333333333"
_PAGE_ORDER = "ORDER BY start_time DESC, trace_id DESC"
_SELECT_ITEM = re.compile(r"(?P<expression>.+?)(?:\s+AS\s+(?P<alias>\w+))?")
_HOUR_EXPRESSION = re.compile(r"toStartOfHour\((?P<column>\w+)\)")
_COUNT_STATEMENT = re.compile(r"\bAS total\b")
_REMAP_FINAL = re.compile(
    r"(?P<relation>\bend_user_id_remap(?:\s+AS\s+\w+)?)\s+FINAL\b"
)
_NIL_UUID = "00000000-0000-0000-0000-000000000000"
USER_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
USER_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


@pytest.fixture(autouse=True)
def _organization_without_simulation_calls(monkeypatch):
    """The trace list asks whether the request's organization has a simulation
    call, which decides whether its traces are read for the recording gate.
    The organization here has no database behind it, so the lookup answers as
    for one with no call (and, as the lookup does, for an unknown one)."""
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: organization is None,
    )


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
# Each NORMAL leaf id, its span column and a threshold to filter with.
NORMAL_THRESHOLDS = [
    pytest.param("tokens", "total_tokens", 10, id="tokens"),
    pytest.param("avg_latency", "latency_ms", 100, id="avg_latency"),
]


def _root(trace_id, start_time, *, span_id=None):
    """One live root span, keyed by its CH25 ``spans`` column names."""
    return {
        "project_id": uuid.UUID(PROJECT),
        "observation_type": "chain",
        "service_name": "svc",
        "trace_id": trace_id,
        "id": span_id or f"root-{trace_id}",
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
        "input": f"input-{span_id or trace_id}",
        "output": f"output-{span_id or trace_id}",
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
    rows are replayed from the same roots by their physical keys. Filter
    predicates are not evaluated here; the chdb tests below execute them.
    """

    def __init__(self, roots):
        self.roots = list(roots)
        self.page_queries = []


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


# Span columns the chdb fixture stores per row; every other column the
# statements read is a constant below.
_CHDB_SPAN_COLUMNS = {
    "project_id": "UUID",
    "observation_type": "String",
    "service_name": "String",
    "trace_id": "String",
    "id": "String",
    "start_time": "DateTime64(6, 'UTC')",
    "_version": "UInt64",
    "is_deleted": "UInt8",
    "parent_span_id": "String",
    "project_version_id": "Nullable(UUID)",
    "name": "String",
    "total_tokens": "Int32",
    "latency_ms": "Int32",
    "input": "Nullable(String)",
    "output": "Nullable(String)",
    "end_time": "Nullable(DateTime64(6, 'UTC'))",
    "end_user_id": "Nullable(UUID)",
}


def _span(trace_id, span_id, minutes_ago, *, version=VERSION, **changes):
    """One live root span row for the chdb fixture."""
    return {
        "project_id": PROJECT,
        "observation_type": "chain",
        "service_name": "svc",
        "trace_id": trace_id,
        "id": span_id,
        "start_time": NOW - timedelta(minutes=minutes_ago),
        "_version": 1,
        "is_deleted": 0,
        "parent_span_id": "",
        "project_version_id": version,
        "name": "root",
        "total_tokens": 20,
        "latency_ms": 500,
        "input": f"input-{span_id}",
        "output": f"output-{span_id}",
        "end_time": None,
        "end_user_id": None,
        **changes,
    }


class _ChdbSpans:
    """Answer the route's page, count, content and user reads by executing them."""

    _lock = threading.Lock()

    def __init__(self, engine, spans):
        self.engine = engine
        self.spans = list(spans)
        self.count_queries = []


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
        # An organization Admin: with no workspace selected, the request reads
        # the project versions of every workspace in its organization.
        user=SimpleNamespace(
            organization=organization,
            has_global_workspace_access=lambda org: True,
        ),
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
        in_scope = versions.no_workspace_objects.filter.return_value
        in_scope.get.return_value = SimpleNamespace(project_id=PROJECT)
        configs.objects.filter.return_value.select_related.return_value = []
        return view._list_traces(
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


def _end_time_filter(value):
    return {
        "column_id": "end_time",
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": "datetime",
            "filter_op": "greater_than",
            "filter_value": value,
        },
    }


def test_span_filter_version_scoped_subquery_uses_latest_span_state():
    cutoff = NOW - timedelta(minutes=30)
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT,
        filters=[_time_filter(), _end_time_filter(cutoff)],
        project_version_id=VERSION,
    )

    page_sql, _ = builder.build(include_root_identity=True, root_row_metrics=True)
    count_sql, _ = builder.build_count_query(root_row_metrics=True)

    for sql in (page_sql, count_sql):
        assert "argMax(is_deleted, _version) AS latest_is_deleted" in sql
        assert (
            "argMax(tuple(project_version_id), _version).1 AS latest_project_version_id"
            in sql
        )
        assert "GROUP BY project_id, trace_id, id, start_time" in sql
        assert "latest_project_version_id = %(project_version_id)s" in sql
        assert "latest_match = 1" in sql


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
    monkeypatch.setattr(trace_view, "TraceViewQueryService", analytics_service)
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
    analytics_service.return_value.run.assert_not_called()


def test_member_without_a_workspace_gets_no_trace_read(monkeypatch):
    from tracer.views import trace as trace_view

    versions = mock.MagicMock()
    # An organization-only scope would find the version; the gate must not.
    org_scope = versions.no_workspace_objects.filter.return_value
    org_scope.filter.return_value.first.return_value = SimpleNamespace(
        project_id=PROJECT
    )
    denied_scope = versions.no_workspace_objects.none.return_value
    denied_scope.filter.return_value.first.return_value = None
    versions.objects.get.return_value = SimpleNamespace(project_id=PROJECT)
    monkeypatch.setattr(trace_view, "ProjectVersion", versions)
    analytics_service = mock.MagicMock()
    monkeypatch.setattr(trace_view, "TraceViewQueryService", analytics_service)
    organization = SimpleNamespace(id="org-a")
    request = SimpleNamespace(
        organization=organization,
        workspace=None,
        user=SimpleNamespace(
            organization=organization,
            has_global_workspace_access=lambda _organization: False,
        ),
        validated_query_data={
            "project_version_id": VERSION,
            "trace_ids": [],
            "filters": [_time_filter(), _normal_filter("tokens", 10)],
            "sort_params": [],
            "page_number": 0,
            "page_size": 25,
        },
    )
    view = trace_view.TraceView.__new__(trace_view.TraceView)
    view.request = request
    with (
        mock.patch("tracer.views.trace.CustomEvalConfig") as configs,
        mock.patch(
            "tracer.views.trace.get_annotation_labels_for_project", return_value=[]
        ),
    ):
        configs.objects.filter.return_value.select_related.return_value = []
        response = unwrap(trace_view.TraceView.list_traces)(view, request)

    assert response.status_code == 400
    analytics_service.return_value.run.assert_not_called()


def test_workspace_less_gate_keeps_the_org_scope_for_org_wide_roles(monkeypatch):
    from tracer.views import trace as trace_view

    versions = mock.MagicMock()
    monkeypatch.setattr(trace_view, "ProjectVersion", versions)
    organization = SimpleNamespace(id="org-a")
    checked = []
    request = SimpleNamespace(
        organization=organization,
        workspace=None,
        user=SimpleNamespace(
            has_global_workspace_access=lambda org: checked.append(org) or True,
        ),
    )

    scope = trace_view._project_version_queryset_for_request(request)

    assert scope is versions.no_workspace_objects.filter.return_value
    versions.no_workspace_objects.none.assert_not_called()
    assert checked == [organization]


def test_version_scoped_user_enrichment_reads_only_that_version():
    identities = [(PROJECT, "trace-a"), (PROJECT, "trace-b")]
    scoped = TraceListQueryBuilderV2(
        project_id=PROJECT, page_size=2, project_version_id=VERSION
    )

    query, params = scoped.build_user_id_query(
        ["trace-a", "trace-b"], trace_identities=identities
    )

    assert params["project_version_id"] == VERSION
    assert re.search(
        r"argMax\(tuple\(sp\.project_version_id\), sp\._version\)\.1"
        r"\s+AS latest_project_version_id",
        query,
    )
    assert re.search(
        r"WHERE latest_is_deleted = 0"
        r"\s+AND latest_project_version_id = %\(project_version_id\)s",
        query,
    )
    unscoped = TraceListQueryBuilderV2(project_id=PROJECT, page_size=2)
    query, _ = unscoped.build_user_id_query(
        ["trace-a", "trace-b"], trace_identities=identities
    )
    assert "project_version_id" not in query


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


