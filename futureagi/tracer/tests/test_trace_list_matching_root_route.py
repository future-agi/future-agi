"""Prototype trace list for filters the bounded reader cannot plan.

``tokens`` / ``avg_latency`` with ``col_type`` NORMAL are not latest-state
filters, so the view reads the page with ``build()``. That page reads only the
latest version of each root, carries the root identity the content replay is
keyed on, compares root-only metric leaves on the page row itself, matches
other span leaves within the requested project version and counts the same
rows exactly.
"""

import json
import re
import threading
import uuid
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest
from clickhouse_driver.util.escape import escape_params

from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.server_readonly import without_query_settings
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.tests.test_trace_root_physical_replay import (
    NOW,
    PROJECT,
    execute,
    make_builder,
    physical_row,
    values_where,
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

    def execute_ch_query(self, query, params, timeout_ms=None, settings=None):
        if "content_physical_keys" in params:
            rows = self._content(params["content_physical_keys"])
        elif "user_trace_identities" in params:
            rows = []
        elif "AS span_name" in query:
            self.page_queries.append(query)
            rows = self._page(query, params["limit"])
        elif "AS total" in query:
            rows = [{"total": len({row["trace_id"] for row in self.roots})}]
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


def _execute_spans(engine, spans, query, params):
    """Execute one generated statement on inline span values (UTC storage)."""
    context = SimpleNamespace(server_info=SimpleNamespace(get_timezone=lambda: "UTC"))
    values = escape_params(
        {
            "columns": ", ".join(
                f"{key} {kind}" for key, kind in _CHDB_SPAN_COLUMNS.items()
            ),
            "rows": tuple(
                tuple(
                    span[key].astimezone(UTC).replace(tzinfo=None).isoformat(sep=" ")
                    if isinstance(span[key], datetime)
                    else span[key]
                    for key in _CHDB_SPAN_COLUMNS
                )
                for span in spans
            ),
        },
        context,
    )
    sql = values_where(without_query_settings(query)) % escape_params(params, context)
    # The fixture remap relation holds final rows already, so read it plainly.
    sql = _REMAP_FINAL.sub(r"\g<relation>", sql)
    if sql.lstrip().startswith("WITH"):
        # Continue the fixture's WITH list with the statement's own entries.
        sql = "," + sql.lstrip()[len("WITH") :]
    statement = f"""WITH spans AS (
        SELECT *, 'trace-name' AS trace_name, 'ok' AS status,
            0.25 AS cost, 3 AS prompt_tokens, 5 AS completion_tokens,
            'model' AS model, 'provider' AS provider,
            CAST(NULL, 'Nullable(UUID)') AS trace_session_id,
            map('company_id', 'company') AS attrs_string,
            map('duration', 2.0) AS attrs_number, map('flag', toUInt8(1)) AS attrs_bool,
            '{{}}' AS attributes_extra, map('source', 'fixture') AS metadata,
            CAST('{{}}', 'JSON(max_dynamic_paths=0)') AS resource_attrs
        FROM values({values["columns"]}, {values["rows"][1:-1]})
    ), traces AS (
        SELECT toUUID('{PROJECT}') AS project_id, 'trace' AS id, '[]' AS tags,
            toUInt64(1) AS _version, toUInt8(0) AS is_deleted
    ), end_user_id_remap AS (
        SELECT toUUID('{_NIL_UUID}') AS old_id, toUUID('{_NIL_UUID}') AS new_id
        WHERE 0
    )
    {sql} SETTINGS max_threads=1, max_memory_usage=536870912
    """
    rows = [
        json.loads(line)
        for line in str(engine.query(statement, "JSONEachRow")).splitlines()
        if line
    ]
    for row in rows:
        for key in ("start_time", "_root_start_hour"):
            if isinstance(row.get(key), str):
                row[key] = datetime.fromisoformat(row[key]).replace(tzinfo=UTC)
        for key in ("_root_version", "total"):
            if key in row:
                row[key] = int(row[key])
    return rows


class _ChdbSpans:
    """Answer the route's page, count, content and user reads by executing them."""

    _lock = threading.Lock()

    def __init__(self, engine, spans):
        self.engine = engine
        self.spans = list(spans)
        self.count_queries = []

    def execute_ch_query(self, query, params, timeout_ms=None, settings=None):
        if _COUNT_STATEMENT.search(query):
            self.count_queries.append(query)
        with self._lock:
            rows = _execute_spans(self.engine, self.spans, query, params)
        return QueryResult(
            data=rows,
            row_count=len(rows),
            backend_used="clickhouse",
            query_time_ms=1.0,
        )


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


def test_normal_filter_pages_complete_the_prefix_past_a_multi_root_trace():
    leaf = _normal_filter("tokens", 10)
    store = _SpansStore(
        [
            *(
                _root("trace-a", NOW - timedelta(minutes=i), span_id=f"root-a{i}")
                for i in range(1, 5)
            ),
            _root("trace-b", NOW - timedelta(minutes=5)),
            _root("trace-c", NOW - timedelta(minutes=6)),
        ]
    )

    pages = []
    for page_number in range(2):
        result = _list_traces(store, [leaf], page_number=page_number, page_size=2)
        assert result[0] == "ok", result
        assert result[1]["metadata"]["total_rows"] == 3
        pages.append(result[1]["table"])

    assert [[row["trace_id"] for row in page] for page in pages] == [
        ["trace-a", "trace-b"],
        ["trace-c"],
    ]
    # The newest root of trace-a supplies its row and its content.
    assert pages[0][0]["input"] == "input-root-a1"


def test_incomplete_distinct_prefix_is_unavailable_not_a_short_page(monkeypatch):
    from tracer.views import trace as trace_view

    monkeypatch.setattr(trace_view, "MAX_NUMBERED_PAGE_WORK_ROWS", 4)
    store = _SpansStore(
        [
            *(
                _root("trace-a", NOW - timedelta(minutes=i), span_id=f"root-a{i}")
                for i in range(1, 6)
            ),
            _root("trace-b", NOW - timedelta(minutes=6)),
        ]
    )

    result = _list_traces(store, [_normal_filter("tokens", 10)], page_size=2)

    assert result[0] == "error", result
    assert result[1][0] == 503


@pytest.mark.parametrize(("leaf_id", "column", "threshold"), NORMAL_THRESHOLDS)
def test_normal_filter_matches_only_roots_of_the_requested_version_on_chdb(
    engine, leaf_id, column, threshold
):
    _assert_legacy_page_route([_normal_filter(leaf_id, threshold)])
    store = _ChdbSpans(
        engine,
        [
            _span("trace-match", "root-match", 1, **{column: threshold * 5}),
            _span("trace-low", "root-low", 2, **{column: threshold // 2}),
            # The same trace id in another project version: only that
            # version's root passes, so this version's root is not listed.
            _span("trace-shared", "root-shared", 3, **{column: threshold // 2}),
            _span(
                "trace-shared",
                "root-shared-other",
                4,
                version=OTHER_VERSION,
                **{column: threshold * 5},
            ),
        ],
    )

    result = _list_traces(store, [_normal_filter(leaf_id, threshold)])

    assert result[0] == "ok", result
    assert [row["trace_id"] for row in result[1]["table"]] == ["trace-match"]
    assert result[1]["table"][0]["input"] == "input-root-match"
    assert result[1]["metadata"]["total_rows"] == 1

    raised = _list_traces(store, [_normal_filter(leaf_id, threshold * 10)])

    assert raised[0] == "ok", raised
    assert raised[1]["table"] == []
    assert raised[1]["metadata"]["total_rows"] == 0
    assert len(store.count_queries) == 2
    assert all("uniqExact(trace_id) AS total" in q for q in store.count_queries)


def test_root_metric_filters_must_hold_on_one_root_on_chdb(engine):
    filters = [_normal_filter("tokens", 10), _normal_filter("avg_latency", 100)]
    _assert_legacy_page_route(filters)
    store = _ChdbSpans(
        engine,
        [
            _span("trace-both", "root-both", 1, total_tokens=20, latency_ms=500),
            # Each root of this trace passes only one of the two filters.
            _span("trace-split", "root-tokens", 2, total_tokens=20, latency_ms=5),
            _span("trace-split", "root-latency", 3, total_tokens=2, latency_ms=500),
        ],
    )

    result = _list_traces(store, filters)

    assert result[0] == "ok", result
    assert [row["trace_id"] for row in result[1]["table"]] == ["trace-both"]
    assert result[1]["metadata"]["total_rows"] == 1


def test_root_whose_latest_version_is_deleted_is_not_listed_on_chdb(engine):
    leaf = _normal_filter("tokens", 10)
    _assert_legacy_page_route([leaf])
    store = _ChdbSpans(
        engine,
        [
            _span("trace-live", "root-live", 1),
            # A live matching version and a newer, not yet merged tombstone.
            _span("trace-gone", "root-gone", 2),
            _span("trace-gone", "root-gone", 2, _version=2, is_deleted=1),
        ],
    )

    result = _list_traces(store, [leaf])

    assert result[0] == "ok", result
    assert [row["trace_id"] for row in result[1]["table"]] == ["trace-live"]
    assert result[1]["table"][0]["input"] == "input-root-live"
    assert result[1]["metadata"]["total_rows"] == 1


def test_only_the_latest_version_of_each_root_is_matched_on_chdb(engine):
    leaf = _normal_filter("tokens", 10)
    _assert_legacy_page_route([leaf])
    store = _ChdbSpans(
        engine,
        [
            # Two unmerged versions with one start time; only the newer matches.
            _span("trace-newer", "root-newer", 1, total_tokens=2),
            _span(
                "trace-newer",
                "root-newer",
                1,
                _version=2,
                total_tokens=50,
                input="input-newer",
            ),
            # Both versions match; the newer one supplies the row.
            _span("trace-both", "root-both", 2, input="input-both-older"),
            _span("trace-both", "root-both", 2, _version=2, input="input-both-newer"),
            # Only the older version matches, so the root no longer does.
            _span("trace-older", "root-older", 3),
            _span("trace-older", "root-older", 3, _version=2, total_tokens=2),
        ],
    )

    result = _list_traces(store, [leaf])

    assert result[0] == "ok", result
    table = result[1]["table"]
    assert [row["trace_id"] for row in table] == ["trace-newer", "trace-both"]
    assert [row["input"] for row in table] == ["input-newer", "input-both-newer"]
    assert result[1]["metadata"]["total_rows"] == 2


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


def test_span_filter_matches_only_spans_of_the_requested_version_on_chdb(engine):
    cutoff = NOW - timedelta(minutes=30)
    leaf = _end_time_filter(cutoff)
    _assert_legacy_page_route([leaf])
    store = _ChdbSpans(
        engine,
        [
            _span("trace-match", "root-match", 1, end_time=NOW),
            # The same trace id in another project version: only that
            # version's span ends after the cutoff, so this version's
            # trace is not listed.
            _span(
                "trace-shared",
                "root-shared",
                40,
                end_time=NOW - timedelta(minutes=39),
            ),
            _span(
                "trace-shared",
                "root-shared-other",
                41,
                version=OTHER_VERSION,
                end_time=NOW,
            ),
        ],
    )

    result = _list_traces(store, [leaf])

    assert result[0] == "ok", result
    assert [row["trace_id"] for row in result[1]["table"]] == ["trace-match"]
    assert result[1]["metadata"]["total_rows"] == 1


def test_span_filter_matches_only_each_spans_latest_version_on_chdb(engine):
    cutoff = NOW - timedelta(minutes=30)
    older_end = NOW - timedelta(minutes=45)
    leaf = _end_time_filter(cutoff)
    _assert_legacy_page_route([leaf])
    store = _ChdbSpans(
        engine,
        [
            # Trace whose child span's latest version matches the filter.
            _span("trace-live", "root-live", 10, end_time=older_end),
            _span(
                "trace-live",
                "child-live",
                9,
                parent_span_id="root-live",
                _version=1,
                end_time=older_end,
            ),
            _span(
                "trace-live",
                "child-live",
                9,
                parent_span_id="root-live",
                _version=2,
                end_time=NOW,
            ),
            # Child span matched in v1, superseded to non-matching value in v2.
            _span("trace-superseded", "root-superseded", 12, end_time=older_end),
            _span(
                "trace-superseded",
                "child-superseded",
                11,
                parent_span_id="root-superseded",
                _version=1,
                end_time=NOW,
            ),
            _span(
                "trace-superseded",
                "child-superseded",
                11,
                parent_span_id="root-superseded",
                _version=2,
                end_time=older_end,
            ),
            # Child span matched in v1, cleared to NULL in v2.
            _span("trace-nulled", "root-nulled", 14, end_time=older_end),
            _span(
                "trace-nulled",
                "child-nulled",
                13,
                parent_span_id="root-nulled",
                _version=1,
                end_time=NOW,
            ),
            _span(
                "trace-nulled",
                "child-nulled",
                13,
                parent_span_id="root-nulled",
                _version=2,
                end_time=None,
            ),
            # Child span matched in v1, soft-deleted in v2.
            _span("trace-deleted", "root-deleted", 16, end_time=older_end),
            _span(
                "trace-deleted",
                "child-deleted",
                15,
                parent_span_id="root-deleted",
                _version=1,
                end_time=NOW,
            ),
            _span(
                "trace-deleted",
                "child-deleted",
                15,
                parent_span_id="root-deleted",
                _version=2,
                is_deleted=1,
                end_time=NOW,
            ),
            # Child span matched in v1 under VERSION, moved to OTHER_VERSION in v2.
            _span("trace-moved", "root-moved", 18, end_time=older_end),
            _span(
                "trace-moved",
                "child-moved",
                17,
                parent_span_id="root-moved",
                _version=1,
                version=VERSION,
                end_time=NOW,
            ),
            _span(
                "trace-moved",
                "child-moved",
                17,
                parent_span_id="root-moved",
                _version=2,
                version=OTHER_VERSION,
                end_time=NOW,
            ),
        ],
    )

    result = _list_traces(store, [leaf])

    assert result[0] == "ok", result
    assert [row["trace_id"] for row in result[1]["table"]] == ["trace-live"]
    assert result[1]["metadata"]["total_rows"] == 1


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
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", analytics_service)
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
    analytics_service.return_value.execute_ch_query.assert_not_called()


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


def test_version_scoped_user_enrichment_returns_that_version_user_on_chdb(engine):
    store = _ChdbSpans(
        engine,
        [
            _span("trace-shared", "root-shared", 2, end_user_id=USER_A),
            # The same trace id in another project version, with a later
            # span and another end user.
            _span(
                "trace-shared",
                "root-shared-other",
                1,
                version=OTHER_VERSION,
                end_user_id=USER_B,
            ),
        ],
    )

    def users(builder):
        query, params = builder.build_user_id_query(
            ["trace-shared"], trace_identities=[(PROJECT, "trace-shared")]
        )
        rows = store.execute_ch_query(query, params).data
        return [
            (row["project_id"], row["trace_id"], row["resolved_end_user_id"])
            for row in rows
        ]

    scoped = TraceListQueryBuilderV2(
        project_id=PROJECT, page_size=2, project_version_id=VERSION
    )
    unscoped = TraceListQueryBuilderV2(project_id=PROJECT, page_size=2)

    assert users(scoped) == [(PROJECT, "trace-shared", USER_A)]
    # Without a version the trace keeps a user: its latest span's user.
    assert users(unscoped) == [(PROJECT, "trace-shared", USER_B)]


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


def test_narrow_projection_root_identity_keys_the_content_replay_on_chdb(engine):
    builder = make_builder(columns=["trace_id"])
    rows = [
        physical_row(),
        physical_row(
            trace_id="trace-b", id="root-b", start_time=NOW - timedelta(minutes=2)
        ),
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
