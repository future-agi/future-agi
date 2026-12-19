"""Per-request trace and span bounds for eval-playground session mapping.

Verifies that ``bounded_session_mapping_scope`` caps:
- trace count before per-trace stub/ClickHouse ``get_trace`` reads or PG ORM queries;
- cumulative spans loaded across traces in ``_ordered_trace_spans`` (CH and PG);
- while memoizing trace/span reads across mapping keys and leaving unscoped
  background callers unaffected.
"""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tracer.utils import eval as eval_utils
from tracer.utils.eval import (
    PLAYGROUND_SESSION_MAPPING_MAX_SPANS,
    PLAYGROUND_SESSION_MAPPING_MAX_TRACES,
    SessionMappingLimitExceededError,
    _ordered_trace_spans,
    _resolve_session_path,
    _session_traces_ch,
    bounded_session_mapping_scope,
)


def _make_trace(trace_id: str, project_id: str = "proj-1", offset_s: int = 0):
    return SimpleNamespace(
        id=trace_id,
        project_id=project_id,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset_s),
    )


def _make_span(span_id: str, offset_s: int = 0):
    return SimpleNamespace(
        id=span_id,
        start_time=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset_s),
    )


def _fake_reader_ctx(reader):
    @contextmanager
    def _ctx():
        yield reader

    return _ctx


def test_ch_session_traces_at_limit_succeeds_and_memoizes(monkeypatch):
    trace_ids = ["t-1", "t-2", "t-3"]
    reader = MagicMock()
    reader.session_trace_ids.return_value = trace_ids
    reader.per_trace_root_span_start_times.return_value = {
        tid: datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=i)
        for i, tid in enumerate(trace_ids)
    }
    get_trace_mock = MagicMock(
        side_effect=lambda tid, reader=None, project_id=None: _make_trace(
            tid, project_id=str(project_id)
        )
    )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _fake_reader_ctx(reader)
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader.get_trace", get_trace_mock
    )

    session = SimpleNamespace(id="sess-1", project_id="proj-1")
    with bounded_session_mapping_scope(max_traces=3, max_spans=10):
        first = _session_traces_ch(session)
        second = _session_traces_ch(session)

    assert [t.id for t in first] == trace_ids
    assert second is first
    assert reader.session_trace_ids.call_count == 1
    assert reader.per_trace_root_span_start_times.call_count == 1
    assert get_trace_mock.call_count == 3


def test_ch_session_traces_over_limit_raises_before_per_trace_reads(monkeypatch):
    trace_ids = ["t-1", "t-2", "t-3", "t-4"]
    reader = MagicMock()
    reader.session_trace_ids.return_value = trace_ids
    get_trace_mock = MagicMock(side_effect=AssertionError("get_trace must not run"))

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _fake_reader_ctx(reader)
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader.get_trace", get_trace_mock
    )

    session = SimpleNamespace(id="sess-over", project_id="proj-1")
    with (
        bounded_session_mapping_scope(max_traces=3, max_spans=10),
        pytest.raises(SessionMappingLimitExceededError) as exc_info,
    ):
        _session_traces_ch(session)

    err = exc_info.value
    assert err.resource == "traces"
    assert err.limit == 3
    assert err.actual == 4
    assert err.code == "session_mapping_trace_limit_exceeded"
    assert "3 traces" in str(err)
    assert reader.per_trace_root_span_start_times.call_count == 0
    assert get_trace_mock.call_count == 0


def test_pg_session_traces_over_limit_raises_before_orm_query(monkeypatch):
    reader = MagicMock()
    reader.session_trace_ids.return_value = ["t-1", "t-2", "t-3"]

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader._read_source", lambda: "postgres"
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _fake_reader_ctx(reader)
    )
    trace_filter = MagicMock(
        side_effect=AssertionError("Trace.objects.filter must not run")
    )
    monkeypatch.setattr(
        eval_utils.Trace, "objects", SimpleNamespace(filter=trace_filter)
    )

    session = SimpleNamespace(id="sess-pg", project_id="proj-1")
    with (
        bounded_session_mapping_scope(max_traces=2, max_spans=10),
        pytest.raises(SessionMappingLimitExceededError) as exc_info,
    ):
        _resolve_session_path(session, "traces.0.input")

    assert exc_info.value.resource == "traces"
    assert exc_info.value.limit == 2
    assert exc_info.value.actual == 3
    assert trace_filter.call_count == 0


def test_ordered_trace_spans_at_limit_across_traces_succeeds_and_memoizes(monkeypatch):
    spans_by_trace = {
        "t-1": [_make_span("s-1", 1), _make_span("s-2", 2), _make_span("s-3", 3)],
        "t-2": [_make_span("s-4", 4), _make_span("s-5", 5)],
    }
    loader = MagicMock(
        side_effect=lambda tid, project_id=None, **kwargs: list(spans_by_trace[tid])
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader._read_source", lambda: "clickhouse"
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader.filter_observation_spans_by_trace",
        loader,
    )
    monkeypatch.setattr(
        eval_utils, "_prime_span_attributes_gate", lambda *a, **kw: None
    )

    t1 = _make_trace("t-1")
    t2 = _make_trace("t-2")
    with bounded_session_mapping_scope(max_traces=10, max_spans=5):
        s1 = _ordered_trace_spans(t1)
        s2 = _ordered_trace_spans(t2)
        s1_again = _ordered_trace_spans(t1)

    assert len(s1) == 3
    assert len(s2) == 2
    assert s1_again is s1
    assert loader.call_count == 2


def test_ordered_trace_spans_over_limit_raises_before_gate_priming(monkeypatch):
    spans_by_trace = {
        "t-1": [_make_span("s-1", 1), _make_span("s-2", 2), _make_span("s-3", 3)],
        "t-2": [_make_span("s-4", 4), _make_span("s-5", 5), _make_span("s-6", 6)],
    }
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader._read_source", lambda: "clickhouse"
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader.filter_observation_spans_by_trace",
        lambda tid, project_id=None, **kwargs: list(spans_by_trace[tid]),
    )
    prime_mock = MagicMock()
    monkeypatch.setattr(eval_utils, "_prime_span_attributes_gate", prime_mock)

    t1 = _make_trace("t-1")
    t2 = _make_trace("t-2")
    with (
        bounded_session_mapping_scope(max_traces=10, max_spans=5),
        pytest.raises(SessionMappingLimitExceededError) as exc_info,
    ):
        _ordered_trace_spans(t1)
        _ordered_trace_spans(t2)

    err = exc_info.value
    assert err.resource == "spans"
    assert err.limit == 5
    assert err.actual == 6
    assert err.code == "session_mapping_span_limit_exceeded"
    assert "5 spans" in str(err)
    assert prime_mock.call_count == 1


def test_pg_ordered_trace_spans_slices_queryset_and_raises_over_limit(monkeypatch):
    sliced_stops: list[int | None] = []

    class _FakeQS:
        def __init__(self, items):
            self._items = items

        def filter(self, **kwargs):
            return self

        def order_by(self, *args):
            return self

        def __getitem__(self, key):
            assert isinstance(key, slice)
            sliced_stops.append(key.stop)
            return self._items[key]

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader._read_source", lambda: "postgres"
    )
    monkeypatch.setattr(
        eval_utils, "_prime_span_attributes_gate", lambda *a, **kw: None
    )

    spans = [_make_span(f"s-{i}", i) for i in range(10)]
    trace = SimpleNamespace(
        id="t-pg", project_id="proj-1", observation_spans=_FakeQS(spans)
    )
    with (
        bounded_session_mapping_scope(max_traces=10, max_spans=3),
        pytest.raises(SessionMappingLimitExceededError) as exc_info,
    ):
        _ordered_trace_spans(trace)

    assert sliced_stops == [4]
    assert exc_info.value.resource == "spans"
    assert exc_info.value.limit == 3
    assert exc_info.value.actual == 4


def test_unbounded_outside_scope_preserves_background_behavior(monkeypatch):
    trace_ids = [f"t-{i}" for i in range(5)]
    reader = MagicMock()
    reader.session_trace_ids.return_value = trace_ids
    reader.per_trace_root_span_start_times.return_value = {
        tid: datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=i)
        for i, tid in enumerate(trace_ids)
    }
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _fake_reader_ctx(reader)
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader.get_trace",
        lambda tid, reader=None, project_id=None: _make_trace(
            tid, project_id=str(project_id)
        ),
    )

    session = SimpleNamespace(id="sess-bg", project_id="proj-1")
    traces = _session_traces_ch(session)
    assert len(traces) == 5


def test_limit_error_contract_and_playground_view_wiring():
    assert PLAYGROUND_SESSION_MAPPING_MAX_TRACES == 200
    assert PLAYGROUND_SESSION_MAPPING_MAX_SPANS == 2_000
    assert not issubclass(SessionMappingLimitExceededError, ValueError)

    sep_src = (
        Path(__file__).resolve().parents[2]
        / "model_hub"
        / "views"
        / "separate_evals.py"
    ).read_text()
    assert "bounded_session_mapping_scope" in sep_src
    assert "except SessionMappingLimitExceededError as exc:" in sep_src
    assert "eval_playground_session_mapping_limit_exceeded" in sep_src
