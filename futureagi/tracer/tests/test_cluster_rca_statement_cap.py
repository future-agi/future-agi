"""Verify every cluster_rca ClickHouse read carries a server-side statement cap."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tracer.services.clickhouse import cluster_rca_spans
from tracer.services.clickhouse.application_read_policy import is_application_read
from tracer.services.clickhouse.client import ClickHouseClient
from tracer.services.clickhouse.cluster_rca_spans import (
    ClusterReadUnavailable,
    aggregate_span_field,
    aggregate_trace_field,
    distinct_sessions,
    error_messages_in_traces,
    list_spans_in_traces,
    read_span,
    search_spans_in_traces,
    search_trace_ids,
    spans_for_trace,
    timeline_trace_counts,
    trace_roots,
    traces_in_session,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2.trajectory_hydration import (
    ENCODING_ITEMS_V1,
    TRAJECTORY_SPAN_COLUMNS,
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)

PROJECT_ID = "22222222-2222-2222-2222-222222222222"
TRACE_ID = "33333333-3333-3333-3333-333333333333"
SPAN_ID = "11111111-1111-1111-1111-111111111111"
SESSION_ID = "44444444-4444-4444-4444-444444444444"


def _trajectory_envelope(content: str) -> str:
    return json.dumps(
        {
            "v": 2,
            "in": {
                "g": ["", ""],
                "r": "m",
                "x": payload_checksum(content),
            },
        }
    )


def _query_result(columns: list[str], rows: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(columns=columns, data=rows)


def _span_row_dict(*, include_trajectory: bool) -> dict:
    row = {
        "span_id": SPAN_ID,
        "trace_id": TRACE_ID,
        "parent_span_id": "",
        "name": "llm.call",
        "observation_type": "llm",
        "operation_name": "chat",
        "status": "OK",
        "status_message": "",
        "latency_ms": 120,
        "start_time": "2026-12-01 00:00:00",
        "end_time": "2026-12-01 00:00:01",
        "input": "preview",
        "output": "reply",
        "model": "gpt-4o",
        "provider": "openai",
        "prompt_tokens": 10,
        "completion_tokens": 20,
        "total_tokens": 30,
        "cost": 0.001,
        "tags": "[]",
        "trace_name": "my-trace",
        "trace_session_id": SESSION_ID,
    }
    if include_trajectory:
        row.update(
            {
                "input_item_hashes": ["h1"],
                "output_item_hashes": [],
                "tool_def_hashes": [],
                "item_scope_id": "scope-1",
                "payload_encoding": ENCODING_ITEMS_V1,
                "payload_envelope": _trajectory_envelope("hydrated-input"),
            }
        )
    return row


def _fake_result_for_query(query: str, *, include_trajectory: bool) -> SimpleNamespace:
    if "FROM trajectory_items" in query:
        return _query_result(
            ["scope_id", "item_hash", "content"],
            [
                {
                    "scope_id": "scope-1",
                    "item_hash": "h1",
                    "content": "hydrated-input",
                }
            ],
        )
    if "SELECT uniqExact(id)" in query and "uniqExact(trace_id)" in query:
        return _query_result(
            ["span_total", "trace_total"],
            [{"span_total": 1, "trace_total": 1}],
        )
    if "SELECT uniqExact(id)" in query or "SELECT uniqExact(trace_id)" in query:
        return _query_result(["total"], [{"total": 1}])
    if "SELECT status_message AS k" in query:
        return _query_result(["k", "c"], [{"k": "boom", "c": 2}])
    if "GROUP BY k ORDER BY c DESC" in query:
        return _query_result(["k", "c"], [{"k": "tool-a", "c": 2}])
    if "GROUP BY b ORDER BY b" in query:
        return _query_result(["b", "c"], [{"b": "2026-12-01 00:00:00", "c": 1}])
    if "SELECT DISTINCT toString(trace_id)" in query:
        return _query_result(["trace_id"], [{"trace_id": TRACE_ID}])
    if "SELECT DISTINCT trace_id" in query:
        return _query_result(["trace_id"], [{"trace_id": TRACE_ID}])
    if "SELECT DISTINCT toString(trace_session_id)" in query:
        return _query_result(["trace_session_id"], [{"trace_session_id": SESSION_ID}])
    if "root_io.1 AS input" in query and "AS trace_session_id" in query:
        cols = [
            "trace_id",
            "input",
            "output",
            "trace_name",
            "trace_session_id",
            "has_error",
            "first_start",
            *TRAJECTORY_SPAN_COLUMNS,
        ]
        return _query_result(
            cols,
            [
                {
                    "trace_id": TRACE_ID,
                    "input": "preview",
                    "output": "reply",
                    "trace_name": "my-trace",
                    "trace_session_id": SESSION_ID,
                    "has_error": 0,
                    "first_start": "2026-12-01 00:00:00",
                    "input_item_hashes": ["h1"],
                    "output_item_hashes": [],
                    "tool_def_hashes": [],
                    "item_scope_id": "scope-1",
                    "payload_encoding": ENCODING_ITEMS_V1,
                    "payload_envelope": _trajectory_envelope("hydrated-input"),
                }
            ],
        )
    if "root_io.1 AS input" in query:
        cols = [
            "trace_id",
            "input",
            "output",
            "trace_name",
            "has_error",
            "first_start",
            *TRAJECTORY_SPAN_COLUMNS,
        ]
        return _query_result(
            cols,
            [
                {
                    "trace_id": TRACE_ID,
                    "input": "preview",
                    "output": "reply",
                    "trace_name": "my-trace",
                    "has_error": 0,
                    "first_start": "2026-12-01 00:00:00",
                    "input_item_hashes": ["h1"],
                    "output_item_hashes": [],
                    "tool_def_hashes": [],
                    "item_scope_id": "scope-1",
                    "payload_encoding": ENCODING_ITEMS_V1,
                    "payload_envelope": _trajectory_envelope("hydrated-input"),
                }
            ],
        )
    if (
        "argMin(input, start_time)" in query
        and "toString(any(trace_session_id))" in query
    ):
        cols = [
            "trace_id",
            "input",
            "output",
            "trace_name",
            "trace_session_id",
            "has_error",
            "first_start",
        ]
        return _query_result(
            cols,
            [
                {
                    "trace_id": TRACE_ID,
                    "input": "preview",
                    "output": "reply",
                    "trace_name": "my-trace",
                    "trace_session_id": SESSION_ID,
                    "has_error": 0,
                    "first_start": "2026-12-01 00:00:00",
                }
            ],
        )
    if "argMin(input, start_time)" in query:
        cols = [
            "trace_id",
            "input",
            "output",
            "trace_name",
            "has_error",
            "first_start",
        ]
        return _query_result(
            cols,
            [
                {
                    "trace_id": TRACE_ID,
                    "input": "preview",
                    "output": "reply",
                    "trace_name": "my-trace",
                    "has_error": 0,
                    "first_start": "2026-12-01 00:00:00",
                }
            ],
        )
    cols = list(cluster_rca_spans._AGENT_SPAN_KEYS)
    if include_trajectory:
        cols.extend(TRAJECTORY_SPAN_COLUMNS)
    return _query_result(cols, [_span_row_dict(include_trajectory=include_trajectory)])


@pytest.mark.parametrize(
    ("reader_call", "include_trajectory", "expected_queries"),
    [
        (lambda: list_spans_in_traces(PROJECT_ID, [TRACE_ID]), False, 2),
        (lambda: list_spans_in_traces(PROJECT_ID, [TRACE_ID]), True, 3),
        (lambda: search_spans_in_traces(PROJECT_ID, [TRACE_ID], "preview"), False, 2),
        (lambda: search_spans_in_traces(PROJECT_ID, [TRACE_ID], "preview"), True, 3),
        (
            lambda: aggregate_span_field(PROJECT_ID, [TRACE_ID], "span_tool_name"),
            False,
            1,
        ),
        (lambda: trace_roots(PROJECT_ID, [TRACE_ID]), False, 1),
        (lambda: trace_roots(PROJECT_ID, [TRACE_ID]), True, 2),
        (lambda: aggregate_trace_field(PROJECT_ID, [TRACE_ID], "version"), False, 1),
        (
            lambda: timeline_trace_counts(PROJECT_ID, [TRACE_ID], bucket="hour"),
            False,
            1,
        ),
        (lambda: search_trace_ids(PROJECT_ID, [TRACE_ID], "preview"), False, 2),
        (lambda: distinct_sessions(PROJECT_ID, [TRACE_ID]), False, 1),
        (lambda: traces_in_session(PROJECT_ID, SESSION_ID), False, 2),
        (lambda: traces_in_session(PROJECT_ID, SESSION_ID), True, 3),
        (lambda: error_messages_in_traces(PROJECT_ID, [TRACE_ID]), False, 1),
    ],
    ids=[
        "list_spans_in_traces-inline",
        "list_spans_in_traces-hydrated",
        "search_spans_in_traces-inline",
        "search_spans_in_traces-hydrated",
        "aggregate_span_field",
        "trace_roots-inline",
        "trace_roots-hydrated",
        "aggregate_trace_field",
        "timeline_trace_counts",
        "search_trace_ids",
        "distinct_sessions",
        "traces_in_session-inline",
        "traces_in_session-hydrated",
        "error_messages_in_traces",
    ],
)
def test_every_cluster_rca_analytics_read_passes_server_execution_cap_ms(
    reader_call, include_trajectory, expected_queries
):
    recorded: list[tuple[str, dict]] = []

    def _fake_execute(query, params=None, *args, **kwargs):
        recorded.append((query, dict(kwargs)))
        return _fake_result_for_query(query, include_trajectory=include_trajectory)

    with (
        patch.object(
            cluster_rca_spans._analytics, "execute_ch_query", side_effect=_fake_execute
        ),
        pinned_read_state(
            TrajectoryReadState.READY
            if include_trajectory
            else TrajectoryReadState.NOT_READY
        ),
    ):
        reader_call()

    cap_ms = cluster_rca_spans._READ_EXECUTION_CAP_MS
    assert len(recorded) == expected_queries
    for query, kwargs in recorded:
        assert kwargs.get("server_execution_cap_ms") == cap_ms, (
            f"missing server_execution_cap_ms on query: {query[:80]}"
        )


def test_execute_read_supports_explicit_cap_override():
    recorded: list[dict] = []

    def _fake_execute(query, params=None, *args, **kwargs):
        recorded.append(dict(kwargs))
        return _query_result(["v"], [{"v": 1}])

    with patch.object(
        cluster_rca_spans._analytics, "execute_ch_query", side_effect=_fake_execute
    ):
        rows = cluster_rca_spans._execute_read(
            "SELECT 1", {}, server_execution_cap_ms=2_500
        )

    assert rows == [(1,)]
    assert recorded == [
        {
            "timeout_ms": cluster_rca_spans._READ_EXECUTION_CAP_MS,
            "settings": cluster_rca_spans._READ_SETTINGS,
            "server_execution_cap_ms": 2_500,
        }
    ]


def test_execute_read_sends_max_execution_time_to_native_clickhouse_driver(monkeypatch):
    client = ClickHouseClient(host="localhost", port=19999, pool_size=1)
    native = Mock()
    native.execute.return_value = ([("sess-1",)], [("trace_session_id", "String")])
    monkeypatch.setattr(client, "_get_client", lambda: native)
    monkeypatch.setattr(client, "_return_client", Mock())
    service = AnalyticsQueryService(ch_client=client)
    monkeypatch.setattr(cluster_rca_spans, "_analytics", service)

    sessions = distinct_sessions(PROJECT_ID, [TRACE_ID])

    assert sessions == ["sess-1"]
    cap_ms = cluster_rca_spans._READ_EXECUTION_CAP_MS
    sent_settings = native.execute.call_args.kwargs["settings"]
    assert sent_settings["max_execution_time"] == cap_ms / 1000.0
    assert sent_settings["timeout_overflow_mode"] == "throw"
    assert not is_application_read()

    # The cap does not persist into subsequent uncapped analytics statements.
    service.execute_ch_query("SELECT 1")
    assert native.execute.call_args.kwargs["settings"]["max_execution_time"] == 0


def test_a_large_cluster_statement_may_exceed_the_default_query_size(monkeypatch):
    """20,000 trace ids are about 800 KB of statement text; ClickHouse parses
    256 KiB of a statement unless the read asks for more."""
    client = ClickHouseClient(host="localhost", port=19999, pool_size=1)
    native = Mock()
    native.execute.return_value = ([("sess-1",)], [("trace_session_id", "String")])
    monkeypatch.setattr(client, "_get_client", lambda: native)
    monkeypatch.setattr(client, "_return_client", Mock())
    monkeypatch.setattr(
        cluster_rca_spans, "_analytics", AnalyticsQueryService(ch_client=client)
    )
    trace_ids = [TRACE_ID] * 20_000

    assert distinct_sessions(PROJECT_ID, trace_ids) == ["sess-1"]

    sent = native.execute.call_args
    assert sent.args[1]["tids"] == trace_ids
    assert sent.kwargs["settings"]["max_query_size"] > 40 * len(trace_ids)


@pytest.mark.parametrize("read_state", list(TrajectoryReadState))
@pytest.mark.parametrize(
    "reader_call",
    [
        lambda: list_spans_in_traces(PROJECT_ID, [TRACE_ID]),
        lambda: aggregate_span_field(PROJECT_ID, [TRACE_ID], "span_status"),
        lambda: aggregate_trace_field(PROJECT_ID, [TRACE_ID], "version"),
        lambda: timeline_trace_counts(PROJECT_ID, [TRACE_ID]),
        lambda: distinct_sessions(PROJECT_ID, [TRACE_ID]),
        lambda: error_messages_in_traces(PROJECT_ID, [TRACE_ID]),
        lambda: trace_roots(PROJECT_ID, [TRACE_ID]),
        lambda: traces_in_session(PROJECT_ID, SESSION_ID),
    ],
    ids=[
        "list_spans_in_traces",
        "aggregate_span_field",
        "aggregate_trace_field",
        "timeline_trace_counts",
        "distinct_sessions",
        "error_messages_in_traces",
        "trace_roots",
        "traces_in_session",
    ],
)
def test_a_failed_cluster_read_is_never_an_empty_result(reader_call, read_state):
    """The agent takes an empty list or a zero count as a fact about the
    cluster, so a read ClickHouse refused must not look like one."""
    with (
        patch.object(
            cluster_rca_spans._analytics,
            "execute_ch_query",
            side_effect=RuntimeError("Max query size exceeded"),
        ),
        pinned_read_state(read_state),
        pytest.raises(ClusterReadUnavailable) as failure,
    ):
        reader_call()
    # The agent reads the text: no server error or statement in it.
    assert "Max query size" not in str(failure.value)


@pytest.mark.parametrize(
    "reader_call",
    [
        lambda: spans_for_trace(PROJECT_ID, TRACE_ID),
        lambda: read_span(PROJECT_ID, SPAN_ID),
    ],
    ids=["spans_for_trace", "read_span"],
)
def test_a_failed_single_trace_read_is_not_a_missing_trace(reader_call):
    with (
        patch.object(
            cluster_rca_spans, "get_reader", side_effect=ConnectionError("refused")
        ),
        pytest.raises(ClusterReadUnavailable),
    ):
        reader_call()


def test_server_timeout_under_execution_cap_is_a_typed_failure(monkeypatch):
    from clickhouse_driver.errors import ErrorCodes, ServerException

    client = ClickHouseClient(host="localhost", port=19999, pool_size=1)
    native = Mock()
    native.execute.side_effect = ServerException(
        "Timeout exceeded", code=ErrorCodes.TIMEOUT_EXCEEDED
    )
    monkeypatch.setattr(client, "_get_client", lambda: native)
    monkeypatch.setattr(client, "_return_client", Mock())
    monkeypatch.setattr(
        cluster_rca_spans, "_analytics", AnalyticsQueryService(ch_client=client)
    )

    with pytest.raises(ClusterReadUnavailable):
        distinct_sessions(PROJECT_ID, [TRACE_ID])
    assert not is_application_read()
    assert client._read_admission.acquire(blocking=False)
    client._read_admission.release()


@pytest.mark.parametrize(
    "reader_call",
    [
        lambda: spans_for_trace(PROJECT_ID, TRACE_ID),
        lambda: read_span(PROJECT_ID, SPAN_ID),
    ],
    ids=["spans_for_trace", "read_span"],
)
def test_reader_backed_cluster_rca_reads_apply_server_execution_cap(
    settings, reader_call
):
    settings.CLICKHOUSE_V2 = {"CH25_SERVER_ENFORCED_READONLY": False}

    class _FakeHttpClient:
        def __init__(self):
            self.closed = False
            self.queries = []

        def query(self, *args, **kwargs):
            self.queries.append((args, kwargs))
            return SimpleNamespace(result_rows=[])

        def close(self):
            self.closed = True

    fake_client = _FakeHttpClient()
    captured: list[dict] = []

    def _fake_get_client(**kwargs):
        captured.append(dict(kwargs))
        return fake_client

    with patch("clickhouse_connect.get_client", side_effect=_fake_get_client):
        reader_call()

    assert len(captured) == 1
    cap_ms = cluster_rca_spans._READ_EXECUTION_CAP_MS
    sent_settings = captured[0]["settings"]
    assert sent_settings["max_execution_time"] == cap_ms / 1000.0
    assert sent_settings["timeout_overflow_mode"] == "throw"
    assert len(fake_client.queries) == 1
    assert fake_client.closed is True
    assert not is_application_read()
