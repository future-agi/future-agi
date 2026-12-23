"""Pin the cluster-RCA span aliasing and ClickHouse search contracts (no DB).

The agent reads span dicts by key, so the raw-SQL (``_rows_to_dicts``) and
CHSpan-folded (``_chspan_to_agent_dict``) paths must emit the identical key set
— drift = a silently-dropped field.

Also pins the query-layer search contract for ``search_spans_in_traces``,
``search_trace_ids``, and ``search_sessions_in_traces``:
- exact ``uniqExact`` counts over the same predicate and project scope as the
  page query, with ``server_execution_cap_ms`` passed on the count call;
- count-read failure (``[]`` on an ungrouped aggregate) maps to ``None`` while
  preserving the fetched page;
- page-read failure maps to ``(None, None)``, distinct from a real empty page
  ``([], (0, 0))`` / ``([], 0)``;
- shared text predicate including ``status_message`` across all three searches.

And pins that every raw read other than the text searches resolves the
ReplacingMergeTree like ``CHSpanReader._dedup_sql``: newest ``_version`` per
span (``trace_id, id``) first, then ``is_deleted = 0`` and the
status/session predicates on that version (the live proof is in
``test_trajectory_surfaces_ch25``). The text searches keep the dev statement,
with the text predicate in the scan.
"""

import re
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.clickhouse import cluster_rca_spans
from tracer.services.clickhouse.cluster_rca_spans import (
    _AGENT_SPAN_KEYS,
    _LATEST_SPANS_KEY_COLS,
    _SEARCH_COUNT_EXECUTION_CAP_MS,
    _SPAN_COLS,
    _SPAN_STORED_COLS,
    _chspan_to_agent_dict,
    _execute_read,
    _latest_spans,
    aggregate_span_field,
    aggregate_trace_field,
    distinct_sessions,
    error_messages_in_traces,
    list_spans_in_traces,
    search_sessions_in_traces,
    search_spans_in_traces,
    search_trace_ids,
    timeline_trace_counts,
    trace_roots,
    traces_in_session,
)
from tracer.services.clickhouse.v2 import trajectory_sql
from tracer.services.clickhouse.v2.span_reader import CHSpan
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)

# The tail of every newest-version subquery (``_latest_spans``).
_DEDUP_TAIL = " ORDER BY _version DESC LIMIT 1 BY trace_id, id)"
# The newest-version subquery's own read of spans: its column list always
# ends with is_deleted. A bound subquery nested in its scope never does.
_DEDUP_FROM = ", is_deleted FROM spans "


def _sample_span() -> CHSpan:
    return CHSpan(
        id="11111111-1111-1111-1111-111111111111",
        project_id="22222222-2222-2222-2222-222222222222",
        trace_id="33333333-3333-3333-3333-333333333333",
        parent_span_id="",
        name="llm.call",
        observation_type="llm",
        operation_name="chat",
        start_time=datetime(2026, 6, 22, 1, 2, 3),
        end_time=datetime(2026, 6, 22, 1, 2, 4),
        latency_ms=1000,
        model="gpt",
        provider="openai",
        prompt_tokens=10,
        completion_tokens=20,
        total_tokens=30,
        cost=0.001,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input="hi",
        output="hello",
        tags="[]",
        span_events="",
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
        trace_name="my-trace",
    )


def test_aliasing_produces_exactly_the_agent_key_contract():
    """The CHSpan-folded path emits exactly the keys the raw-SQL path does."""
    d = _chspan_to_agent_dict(_sample_span())
    assert set(d.keys()) == set(_AGENT_SPAN_KEYS)


def test_aliasing_maps_id_trace_name_and_stringifies_times():
    d = _chspan_to_agent_dict(_sample_span())
    assert d["span_id"] == "11111111-1111-1111-1111-111111111111"  # CHSpan.id alias
    assert d["trace_name"] == "my-trace"  # trace-level denormalized field
    assert d["start_time"] == "2026-06-22 01:02:03"  # stringified, prior shape
    assert d["end_time"] == "2026-06-22 01:02:04"


def _raw_span_row(span_id: str, trace_id: str) -> tuple:
    return (
        span_id,
        trace_id,
        "",
        "tool.call",
        "tool",
        "call",
        "ERROR",
        "RateLimitReached 429",
        100,
        "2026-06-22 01:02:03",
        "2026-06-22 01:02:04",
        "req",
        "RateLimitReached 429",
        "gpt",
        "openai",
        10,
        20,
        30,
        0.001,
        "[]",
        "my-trace",
        "sess-1",
    )


def _predicate_after_from(sql: str) -> str:
    after_from = sql.split("FROM spans ", 1)[1]
    for clause in (" ORDER BY ", " LIMIT "):
        if clause in after_from:
            after_from = after_from.split(clause, 1)[0]
    return after_from.strip()


def _query_result(columns: list[str], rows: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(columns=columns, data=rows)


def test_execute_read_forwards_server_execution_cap_ms_and_none_on_error():
    ok_res = _query_result(["c"], [{"c": 7}])
    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
        return_value=ok_res,
    ) as mock_exec:
        out = _execute_read(
            "SELECT 7",
            {"pid": "proj-1"},
            server_execution_cap_ms=4321,
        )

    assert out == [(7,)]
    assert mock_exec.call_args.kwargs["server_execution_cap_ms"] == 4321

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
        side_effect=RuntimeError("ch down"),
    ):
        assert _execute_read("SELECT 1", {}) == []
        assert _execute_read("SELECT 1", {}, none_on_error=True) is None


def test_search_spans_returns_uniq_exact_counts_over_same_predicate():
    seen: list[tuple[str, dict, dict]] = []
    responses = [
        [_raw_span_row("sp-1", "tr-1"), _raw_span_row("sp-2", "tr-2")],
        [(47, 20)],
    ]

    def _fake_read(sql: str, params: dict, **kwargs) -> list:
        seen.append((sql, dict(params), dict(kwargs)))
        return responses[len(seen) - 1]

    with (
        patch(
            "tracer.services.clickhouse.cluster_rca_spans._execute_read",
            side_effect=_fake_read,
        ),
        pinned_read_state(TrajectoryReadState.NOT_READY),
    ):
        rows, counts = search_spans_in_traces(
            "proj-1", ["tr-1", "tr-2", "tr-3"], "429", limit=2
        )

    assert rows is not None
    assert len(rows) == 2
    assert counts == (47, 20)
    assert len(seen) == 2
    assert seen[0][2].get("none_on_error") is True
    assert "uniqExact(id), uniqExact(trace_id)" in seen[1][0]
    assert _predicate_after_from(seen[0][0]) == _predicate_after_from(seen[1][0])
    assert seen[1][1] == {
        "pid": "proj-1",
        "tids": ["tr-1", "tr-2", "tr-3"],
        "q": "429",
    }
    cap = seen[1][2].get("server_execution_cap_ms")
    assert cap == _SEARCH_COUNT_EXECUTION_CAP_MS


def test_search_spans_maps_empty_count_read_to_none_not_zero():
    """An aggregate with no GROUP BY returns [] only when _execute_read failed."""
    responses = [
        [_raw_span_row("sp-1", "tr-1"), _raw_span_row("sp-2", "tr-2")],
        [],
    ]

    with (
        patch(
            "tracer.services.clickhouse.cluster_rca_spans._execute_read",
            side_effect=responses,
        ),
        pinned_read_state(TrajectoryReadState.NOT_READY),
    ):
        rows, counts = search_spans_in_traces("proj-1", ["tr-1", "tr-2"], "429")

    assert rows is not None
    assert len(rows) == 2
    assert counts is None


def test_search_spans_preserves_legitimate_zero_match_row():
    with (
        patch(
            "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
            side_effect=[
                _query_result(list(_AGENT_SPAN_KEYS), []),
            ],
        ) as mock_exec,
        pinned_read_state(TrajectoryReadState.NOT_READY),
    ):
        rows, counts = search_spans_in_traces("proj-1", ["tr-1"], "absent")

    assert rows == []
    assert counts == (0, 0)
    assert mock_exec.call_count == 1


def test_search_spans_short_circuits_empty_input():
    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read"
    ) as mock_read:
        assert search_spans_in_traces("proj-1", [], "429") == ([], (0, 0))
        assert search_spans_in_traces("proj-1", ["tr-1"], "") == ([], (0, 0))
        mock_read.assert_not_called()


def test_search_trace_ids_returns_uniq_exact_total_and_maps_failure_to_none():
    seen: list[tuple[str, dict, dict]] = []
    responses = [[("tr-1",), ("tr-2",)], [(26,)]]

    def _fake_read(sql: str, params: dict, **kwargs) -> list:
        seen.append((sql, dict(params), dict(kwargs)))
        return responses[len(seen) - 1]

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=_fake_read,
    ):
        matched, total = search_trace_ids("proj-1", ["tr-1", "tr-2"], "429", limit=2)

    assert matched == ["tr-1", "tr-2"]
    assert total == 26
    assert seen[0][2].get("none_on_error") is True
    assert "uniqExact(trace_id)" in seen[1][0]
    assert _predicate_after_from(seen[0][0]) == _predicate_after_from(seen[1][0])
    cap = seen[1][2].get("server_execution_cap_ms")
    assert cap == _SEARCH_COUNT_EXECUTION_CAP_MS

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=[[("tr-1",)], []],
    ):
        matched_fail, total_fail = search_trace_ids("proj-1", ["tr-1"], "429")
    assert matched_fail == ["tr-1"]
    assert total_fail is None

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
        side_effect=[
            _query_result(["trace_id"], []),
        ],
    ) as mock_exec:
        assert search_trace_ids("proj-1", ["tr-1"], "absent") == ([], 0)
    assert mock_exec.call_count == 1

    assert search_trace_ids("proj-1", [], "429") == ([], 0)


def test_search_sessions_in_traces_counts_and_maps_failure_to_none():
    seen: list[tuple[str, dict, dict]] = []
    responses = [[("sess-1",), ("sess-2",)], [(12, 45)]]

    def _fake_read(sql: str, params: dict, **kwargs) -> list:
        seen.append((sql, dict(params), dict(kwargs)))
        return responses[len(seen) - 1]

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=_fake_read,
    ):
        sessions, counts = search_sessions_in_traces(
            "proj-1", ["tr-1", "tr-2"], "429", limit=2
        )

    assert sessions == ["sess-1", "sess-2"]
    assert counts == (12, 45)
    assert seen[0][2].get("none_on_error") is True
    assert "uniqExact(trace_session_id)" in seen[1][0]
    assert "uniqExact(trace_id)" in seen[1][0]
    assert _predicate_after_from(seen[0][0]) == _predicate_after_from(seen[1][0])
    cap = seen[1][2].get("server_execution_cap_ms")
    assert cap == _SEARCH_COUNT_EXECUTION_CAP_MS

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=[[("sess-1",)], []],
    ):
        sessions_fail, counts_fail = search_sessions_in_traces(
            "proj-1", ["tr-1", "tr-2"], "429"
        )
    assert sessions_fail == ["sess-1"]
    assert counts_fail is None

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
        side_effect=[
            _query_result(["sid"], []),
        ],
    ) as mock_exec:
        assert search_sessions_in_traces("proj-1", ["tr-1"], "absent") == ([], (0, 0))
    assert mock_exec.call_count == 1

    assert search_sessions_in_traces("proj-1", [], "429") == ([], (0, 0))


def test_failed_page_read_returns_none_even_when_count_would_succeed():
    """Each search distinguishes a failed page read from a real empty page."""
    with (
        patch(
            "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
            side_effect=[
                RuntimeError("page read failed"),
                _query_result(["s", "t"], [{"s": 10, "t": 5}]),
            ],
        ),
        pinned_read_state(TrajectoryReadState.NOT_READY),
    ):
        assert search_spans_in_traces("proj-1", ["tr-1"], "429") == (None, None)

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
        side_effect=[
            RuntimeError("page read failed"),
            _query_result(["t"], [{"t": 5}]),
        ],
    ):
        assert search_trace_ids("proj-1", ["tr-1"], "429") == (None, None)

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
        side_effect=[
            RuntimeError("page read failed"),
            _query_result(["s", "t"], [{"s": 3, "t": 5}]),
        ],
    ):
        assert search_sessions_in_traces("proj-1", ["tr-1"], "429") == (None, None)


def test_search_count_queries_pin_project_id_scope():
    count_calls: list[tuple[str, dict]] = []

    def _fake_read(sql: str, params: dict, **kwargs) -> list:
        if "uniqExact(" in sql:
            count_calls.append((sql, dict(params)))
            if "uniqExact(id)" in sql or "trace_session_id" in sql:
                return [(1, 1)]
            return [(1,)]
        if "SELECT DISTINCT toString(trace_session_id)" in sql:
            return [("sess-1",)]
        if "SELECT DISTINCT toString(trace_id)" in sql:
            return [("tr-1",)]
        return [_raw_span_row("sp-1", "tr-1")]

    with (
        patch(
            "tracer.services.clickhouse.cluster_rca_spans._execute_read",
            side_effect=_fake_read,
        ),
        pinned_read_state(TrajectoryReadState.NOT_READY),
    ):
        search_spans_in_traces("proj-1", ["tr-1"], "429")
        search_trace_ids("proj-1", ["tr-1"], "429")
        search_sessions_in_traces("proj-1", ["tr-1"], "429")

    assert len(count_calls) == 3
    for sql, params in count_calls:
        assert "PREWHERE project_id = %(pid)s AND is_deleted = 0" in sql
        assert "trace_id IN %(tids)s" in sql
        assert "toString(trace_id)" not in sql
        assert params["pid"] == "proj-1"


def test_search_spans_traces_and_sessions_share_status_message_predicate():
    """A status_message-only match yields identical matched_traces across searches."""
    span = {
        "span_id": "sp-1",
        "trace_id": "tr-1",
        "trace_session_id": "sess-1",
        "input": "ordinary prompt",
        "output": "ordinary reply",
        "name": "tool.call",
        "status_message": "QuotaExceeded only here",
    }

    def _eval_sql(sql: str, params: dict, **kwargs) -> list:
        q = params["q"].lower()
        # The predicate, not the projection (_SPAN_COLS names the column).
        checks_status = "positionCaseInsensitive(status_message" in sql
        matched = (
            q in span["input"].lower()
            or q in span["output"].lower()
            or q in span["name"].lower()
            or (checks_status and q in span["status_message"].lower())
        )
        if "uniqExact(id), uniqExact(trace_id)" in sql:
            return [(1, 1)] if matched else [(0, 0)]
        if "uniqExact(trace_session_id), uniqExact(trace_id)" in sql:
            return [(1, 1)] if matched else [(0, 0)]
        if "uniqExact(trace_id)" in sql:
            return [(1,)] if matched else [(0,)]
        if "SELECT DISTINCT toString(trace_session_id)" in sql:
            return [(span["trace_session_id"],)] if matched else []
        if "SELECT DISTINCT toString(trace_id)" in sql:
            return [(span["trace_id"],)] if matched else []
        return [_raw_span_row("sp-1", "tr-1")] if matched else []

    with (
        patch(
            "tracer.services.clickhouse.cluster_rca_spans._execute_read",
            side_effect=_eval_sql,
        ),
        pinned_read_state(TrajectoryReadState.NOT_READY),
    ):
        _, span_counts = search_spans_in_traces("proj-1", ["tr-1"], "QuotaExceeded")
        _, trace_total = search_trace_ids("proj-1", ["tr-1"], "QuotaExceeded")
        _, session_counts = search_sessions_in_traces(
            "proj-1",
            ["tr-1"],
            "QuotaExceeded",
        )

    assert span_counts == (1, 1)
    assert trace_total == 1
    assert session_counts == (1, 1)


def test_search_sessions_resolves_session_at_trace_level_for_child_span_match():
    """A match in a child span with NULL trace_session_id still finds the
    session stamped only on the trace's root span (collector-written shape),
    instead of reporting a false zero."""
    spans = [
        {"trace_id": "tr-1", "trace_session_id": "sess-root", "text": "weather?"},
        {"trace_id": "tr-1", "trace_session_id": None, "text": "upstream timeout"},
        {"trace_id": "tr-2", "trace_session_id": "sess-other", "text": "all good"},
    ]
    seen: list[str] = []

    def _eval_sql(sql: str, params: dict, **kwargs) -> list:
        seen.append(sql)
        q = params["q"].lower()
        scoped = [s for s in spans if s["trace_id"] in params["tids"]]
        if "WHERE trace_id IN (SELECT trace_id FROM spans " in sql:
            # Text predicate picks traces; the session comes from any span of
            # those traces that carries one.
            hit = {s["trace_id"] for s in scoped if q in s["text"].lower()}
            rows = [s for s in scoped if s["trace_id"] in hit and s["trace_session_id"]]
        else:
            # Span-level: the matching span itself must carry the session.
            rows = [
                s for s in scoped if s["trace_session_id"] and q in s["text"].lower()
            ]
        if "uniqExact(trace_session_id), uniqExact(trace_id)" in sql:
            return [
                (
                    len({r["trace_session_id"] for r in rows}),
                    len({r["trace_id"] for r in rows}),
                )
            ]
        return [(sid,) for sid in sorted({r["trace_session_id"] for r in rows})]

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=_eval_sql,
    ):
        sessions, counts = search_sessions_in_traces(
            "proj-1", ["tr-1", "tr-2"], "timeout"
        )

    assert sessions == ["sess-root"]
    assert counts == (1, 1)
    # The text-match subquery must not require a session on the matching span.
    for sql in seen:
        inner = sql.split("WHERE trace_id IN (", 1)[1]
        assert "positionCaseInsensitive(status_message" in inner
        assert "trace_session_id" not in inner
        assert "AND trace_session_id IS NOT NULL" in sql.split("WHERE trace_id IN (")[0]


# --------------------------------------------------------------------------- #
# Newest version first (CHSpanReader._dedup_sql semantics) at every raw read
# --------------------------------------------------------------------------- #

_PID = "proj-1"
_TIDS = ["tr-1", "tr-2"]
_RAW_READERS = {
    "aggregate_span_field": lambda: aggregate_span_field(_PID, _TIDS, "span_tool_name"),
    "aggregate_trace_field": lambda: aggregate_trace_field(_PID, _TIDS, "version"),
    "distinct_sessions": lambda: distinct_sessions(_PID, _TIDS),
    "error_messages_in_traces": lambda: error_messages_in_traces(_PID, _TIDS),
    "list_spans_in_traces": lambda: list_spans_in_traces(_PID, _TIDS),
    "timeline_trace_counts": lambda: timeline_trace_counts(_PID, _TIDS),
    "trace_roots": lambda: trace_roots(_PID, _TIDS),
    "traces_in_session": lambda: traces_in_session(_PID, "sess-1"),
}
# The text searches keep the dev statement: the text predicate in the scan.
_SEARCH_READERS = {
    "search_sessions_in_traces": lambda: search_sessions_in_traces(_PID, _TIDS, "429"),
    "search_spans_in_traces": lambda: search_spans_in_traces(_PID, _TIDS, "429"),
    "search_trace_ids": lambda: search_trace_ids(_PID, _TIDS, "429"),
}
# The scope of a dev search scan and of a logical one, each followed by the
# text predicate: tombstones are dropped in the scan, before any predicate.
_DEV_SEARCH_SCAN = (
    "FROM spans PREWHERE project_id = %(pid)s AND is_deleted = 0 "
    "AND trace_id IN %(tids)s WHERE "
)
_LOGICAL_SEARCH_SCAN = (
    "FROM (SELECT *, trace_name FROM spans "
    "PREWHERE project_id = %(pid)s "
    "AND trace_id IN (SELECT rca_trace_id FROM rca_traces) "
    "WHERE is_deleted = 0) AS rca_rows "
)
# traces_in_session bounds its dedup by the spans any version stamps with
# the session (the rows the dev read touched), never by whole traces.
_SESSION_DEDUP_SCOPE = (
    "WHERE project_id = %(pid)s AND id IN (SELECT id FROM spans "
    "WHERE project_id = %(pid)s AND toString(trace_session_id) = %(sid)s)"
)
_READ_STATES = [
    pytest.param(TrajectoryReadState.NOT_READY, False, id="not_ready"),
    pytest.param(TrajectoryReadState.READY, False, id="ready-inline-scope"),
    pytest.param(TrajectoryReadState.READY, True, id="ready-compacted-scope"),
]


def _captured_reads(reader, state, compacted) -> list[str]:
    seen: list[str] = []

    def _capture(sql: str, _params: dict, **_kwargs) -> list:
        seen.append(sql)
        return []

    with (
        patch.object(cluster_rca_spans, "_execute_read", side_effect=_capture),
        patch.object(cluster_rca_spans, "_execute_read_raising", side_effect=_capture),
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(compacted),
    ):
        reader()
    return seen


def _dedup_parts(sql: str) -> list[tuple[str, str]]:
    """``(scope, rest)`` per newest-version subquery: the predicate of its
    own read of spans (a bound subquery nested in it included), and the text
    after the subquery closes."""
    chunks = sql.split(_DEDUP_TAIL)
    parts = []
    for chunk, rest in zip(chunks, chunks[1:], strict=False):
        assert _DEDUP_FROM in chunk, chunk
        parts.append((chunk.rsplit(_DEDUP_FROM, 1)[1], rest))
    return parts


@pytest.mark.parametrize(("state", "compacted"), _READ_STATES)
@pytest.mark.parametrize("name", sorted(_RAW_READERS))
def test_every_raw_read_takes_the_newest_version_before_any_filter(
    name, state, compacted
):
    """Inside the dedup only what every version of a span shares (project,
    trace set, id) bounds the rows; ``is_deleted = 0`` is the first predicate
    on the newest version. Otherwise a span whose newest version is a
    tombstone or an update comes back as an older version."""
    seen = _captured_reads(_RAW_READERS[name], state, compacted)
    assert seen, f"{name} sent no statement"
    for sql in seen:
        parts = _dedup_parts(sql)
        assert parts, f"{name} reads spans without the newest-version dedup:\n{sql}"
        for scope, rest in parts:
            assert scope in (
                "WHERE project_id = %(pid)s AND trace_id IN %(tids)s",
                _SESSION_DEDUP_SCOPE,
            ), f"{name} bounds its dedup by {scope!r}"
            assert re.match(r" AS \w+\s+WHERE is_deleted = 0\b", rest), (
                f"{name}: is_deleted = 0 is not the first filter after the dedup"
            )


@pytest.mark.parametrize(("state", "compacted"), _READ_STATES)
def test_traces_in_session_bounds_its_dedup_by_the_session_spans_ids(state, compacted):
    """The dedup reads every version of the spans any version stamps with
    the session (not every span of their traces), and the session is matched
    on the newest version, after the dedup."""
    (sql,) = _captured_reads(_RAW_READERS["traces_in_session"], state, compacted)
    ((scope, rest),) = _dedup_parts(sql)
    assert scope == _SESSION_DEDUP_SCOPE
    assert "SELECT trace_id FROM spans" not in sql
    assert "AND toString(trace_session_id) = %(sid)s" in rest


@pytest.mark.parametrize(
    ("name", "predicate"),
    [
        ("error_messages_in_traces", "status = 'ERROR'"),
        ("aggregate_span_field", "observation_type = 'tool'"),
        ("distinct_sessions", "trace_session_id IS NOT NULL"),
        ("traces_in_session", "toString(trace_session_id) = %(sid)s"),
    ],
)
def test_status_and_session_predicates_match_the_newest_version(name, predicate):
    """A span updated from ERROR to OK, or whose session changed, is matched
    on its newest version, never on an older one."""
    sql = _captured_reads(_RAW_READERS[name], TrajectoryReadState.NOT_READY, False)[0]
    assert sql.rindex(predicate) > sql.index(_DEDUP_TAIL)


@pytest.mark.parametrize(("state", "compacted"), _READ_STATES)
@pytest.mark.parametrize("name", sorted(_SEARCH_READERS))
def test_text_searches_keep_the_dev_scan(name, state, compacted):
    """The text predicate runs in the scan, as on dev: no newest-version
    subquery sorts every version's input and output before it filters."""
    seen = _captured_reads(_SEARCH_READERS[name], state, compacted)
    assert seen, f"{name} sent no statement"
    for sql in seen:
        assert _DEV_SEARCH_SCAN in sql or _LOGICAL_SEARCH_SCAN in sql, sql
        assert "ORDER BY _version" not in sql
        assert _DEDUP_FROM not in sql


@pytest.mark.parametrize("name", sorted(_SEARCH_READERS))
def test_guarded_search_drops_tombstones_before_the_inline_scope_guard(name):
    """In a scope the item gate found without items the guard's markers sit
    in WHERE, with ``is_deleted = 0`` in the explicit PREWHERE before them
    (dev's ordering): a tombstone row is dropped before the markers run, not
    left to the order ClickHouse evaluates WHERE conjuncts in."""
    seen = _captured_reads(_SEARCH_READERS[name], TrajectoryReadState.READY, False)
    assert seen, f"{name} sent no statement"
    for sql in seen:
        assert "throwIf(" in sql
        prewheres = [m.start() for m in re.finditer(r"\bPREWHERE ", sql)]
        assert prewheres, sql
        for start in prewheres:
            clause = sql[start : sql.index(" WHERE ", start)]
            assert "AND is_deleted = 0" in clause, clause
            assert "throwIf" not in clause, clause


def test_latest_spans_keeps_the_newest_version_per_span_and_carries_is_deleted():
    sql = _latest_spans("WHERE project_id = %(pid)s", ("input", "id"))
    head, tail = sql.split(" FROM spans ", 1)
    selected = head.removeprefix("(SELECT ").split(", ")
    # Each column once, under its stored name, with the key and the flag.
    assert len(selected) == len(set(selected))
    assert set(selected) == {*_LATEST_SPANS_KEY_COLS, "input", "is_deleted"}
    assert selected[-1] == "is_deleted"
    # Newest _version per span id: an older row of the id under another
    # sorting key (a moved key the writer could not retire) never wins.
    assert tail == f"WHERE project_id = %(pid)s{_DEDUP_TAIL} AS latest_spans"
    # The key columns the enclosing reads filter, order and group on.
    assert {"trace_id", "id", "start_time", "observation_type"} <= set(
        _LATEST_SPANS_KEY_COLS
    )


def test_stored_columns_back_every_projected_span_column():
    """The outer _SPAN_COLS projection reads only what the subquery carries."""
    for expr, stored in zip(_SPAN_COLS, _SPAN_STORED_COLS, strict=True):
        assert re.search(rf"\b{stored}\b", expr.split(" AS ")[0]), (expr, stored)
