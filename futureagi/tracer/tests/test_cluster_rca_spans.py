"""Pin the cluster-RCA span aliasing contract (no DB).

The agent reads span dicts by key, so the raw-SQL (``_rows_to_dicts``) and
CHSpan-folded (``_chspan_to_agent_dict``) paths must emit the identical key set
— drift = a silently-dropped field.
"""

from datetime import datetime
from unittest.mock import patch

from tracer.services.clickhouse.cluster_rca_spans import (
    _AGENT_SPAN_KEYS,
    _chspan_to_agent_dict,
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


def test_search_spans_returns_uniq_exact_counts_over_same_predicate():
    seen: list[tuple[str, dict]] = []
    responses = [
        [_raw_span_row("sp-1", "tr-1"), _raw_span_row("sp-2", "tr-2")],
        [(47, 20)],
    ]

    def _fake_read(sql: str, params: dict) -> list:
        seen.append((sql, dict(params)))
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

    assert len(rows) == 2
    assert counts == (47, 20)
    assert len(seen) == 2
    assert "uniqExact(id), uniqExact(trace_id)" in seen[1][0]
    assert _predicate_after_from(seen[0][0]) == _predicate_after_from(seen[1][0])
    assert seen[1][1] == {
        "pid": "proj-1",
        "tids": ["tr-1", "tr-2", "tr-3"],
        "q": "429",
    }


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

    assert len(rows) == 2
    assert counts is None


def test_search_spans_preserves_legitimate_zero_match_row():
    with (
        patch(
            "tracer.services.clickhouse.cluster_rca_spans._execute_read",
            side_effect=[[], [(0, 0)]],
        ),
        patch(
            "tracer.services.clickhouse.v2.trajectory_hydration."
            "is_trajectory_store_read_enabled",
            return_value=False,
        ),
    ):
        rows, counts = search_spans_in_traces("proj-1", ["tr-1"], "absent")

    assert rows == []
    assert counts == (0, 0)


def test_search_spans_short_circuits_empty_input():
    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read"
    ) as mock_read:
        assert search_spans_in_traces("proj-1", [], "429") == ([], (0, 0))
        assert search_spans_in_traces("proj-1", ["tr-1"], "") == ([], (0, 0))
        mock_read.assert_not_called()


def test_search_trace_ids_returns_uniq_exact_total_and_maps_failure_to_none():
    seen: list[tuple[str, dict]] = []
    responses = [[("tr-1",), ("tr-2",)], [(26,)]]

    def _fake_read(sql: str, params: dict) -> list:
        seen.append((sql, dict(params)))
        return responses[len(seen) - 1]

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=_fake_read,
    ):
        matched, total = search_trace_ids("proj-1", ["tr-1", "tr-2"], "429", limit=2)

    assert matched == ["tr-1", "tr-2"]
    assert total == 26
    assert "uniqExact(trace_id)" in seen[1][0]
    assert _predicate_after_from(seen[0][0]) == _predicate_after_from(seen[1][0])

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=[[("tr-1",)], []],
    ):
        matched_fail, total_fail = search_trace_ids("proj-1", ["tr-1"], "429")
    assert matched_fail == ["tr-1"]
    assert total_fail is None

    with patch(
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=[[], [(0,)]],
    ):
        assert search_trace_ids("proj-1", ["tr-1"], "absent") == ([], 0)

    assert search_trace_ids("proj-1", [], "429") == ([], 0)


def test_search_sessions_in_traces_counts_and_maps_failure_to_none():
    seen: list[tuple[str, dict]] = []
    responses = [[("sess-1",), ("sess-2",)], [(12, 45)]]

    def _fake_read(sql: str, params: dict) -> list:
        seen.append((sql, dict(params)))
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
    assert "uniqExact(toString(trace_session_id))" in seen[1][0]
    assert "uniqExact(trace_id)" in seen[1][0]
    assert _predicate_after_from(seen[0][0]) == _predicate_after_from(seen[1][0])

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
        "tracer.services.clickhouse.cluster_rca_spans._execute_read",
        side_effect=[[], [(0, 0)]],
    ):
        assert search_sessions_in_traces("proj-1", ["tr-1"], "absent") == ([], (0, 0))

    assert search_sessions_in_traces("proj-1", [], "429") == ([], (0, 0))
