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
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from tracer.services.clickhouse.cluster_rca_spans import (
    _AGENT_SPAN_KEYS,
    _SEARCH_COUNT_EXECUTION_CAP_MS,
    _chspan_to_agent_dict,
    _execute_read,
    search_sessions_in_traces,
    search_spans_in_traces,
    search_trace_ids,
)
from tracer.services.clickhouse.v2.span_reader import CHSpan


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
        patch(
            "tracer.services.clickhouse.v2.trajectory_hydration."
            "is_trajectory_store_read_enabled",
            return_value=False,
        ),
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
        patch(
            "tracer.services.clickhouse.v2.trajectory_hydration."
            "is_trajectory_store_read_enabled",
            return_value=False,
        ),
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
        patch(
            "tracer.services.clickhouse.v2.trajectory_hydration."
            "is_trajectory_store_read_enabled",
            return_value=False,
        ),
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
        patch(
            "tracer.services.clickhouse.v2.trajectory_hydration."
            "is_trajectory_store_read_enabled",
            return_value=False,
        ),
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
        patch(
            "tracer.services.clickhouse.v2.trajectory_hydration."
            "is_trajectory_store_read_enabled",
            return_value=False,
        ),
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
        checks_status = "status_message" in sql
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
        patch(
            "tracer.services.clickhouse.v2.trajectory_hydration."
            "is_trajectory_store_read_enabled",
            return_value=False,
        ),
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
