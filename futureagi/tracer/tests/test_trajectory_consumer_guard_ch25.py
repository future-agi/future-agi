"""Live ClickHouse 25.3 proof that the background and LLM consumers of span
content get the full rebuilt content of a compacted span, or refuse it.

The data is the reader-surface set (``test_trajectory_surfaces_ch25``): every
conversation input of COMPACT is ``items_v1`` (a preview in ``input``, its
items in ``trajectory_items``); INLINE holds the same span ids as plain dev
rows; the tool call, the activity root and every output stay inline in both.

Each consumer runs on the real ``CHSpanReader`` three ways:

- COMPACT with the store READY: the full content, equal to the INLINE read.
- COMPACT under the kill switch (KILLED): every compacted side is a preview
  marked missing; the consumer refuses it (or skips that trace/unit), while
  the inline spans of the same project still read as before.
- INLINE with the store NOT_READY (the dev statement): the control.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from conftest import _ch_test_apply_v2_schema
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_UNAVAILABLE_TEXT,
    TrajectoryContentUnavailable,
    TrajectoryReadState,
    pinned_read_state,
)
from tracer.tests.test_trajectory_surfaces_ch25 import (
    COMPACT,
    CONV1,
    CONV3,
    CONV_MEDIA,
    INLINE,
    T1,
    T3,
    T4,
    _insert,
    _open,
    _rows,
    _span_id,
)

pytestmark = pytest.mark.integration

READY = TrajectoryReadState.READY
NOT_READY = TrajectoryReadState.NOT_READY
KILLED = TrajectoryReadState.KILLED
READER = "tracer.services.clickhouse.v2.get_reader"


@pytest.fixture(autouse=True)
def _fresh_state_cache():
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()


@pytest.fixture(scope="module")
def ch():
    stack, database, http, native = _open("test_traj_guard_", _ch_test_apply_v2_schema)
    with stack:
        for project in (COMPACT, INLINE):
            spans, items = _rows(project)
            if items:
                _insert(http, "trajectory_items", items)
            _insert(http, "spans", spans)
        yield SimpleNamespace(database=database, http=http, native=native)


def _reader(ch, **returns):
    """A ``CHSpanReader`` over the private database that never closes the
    module's client; ``returns`` stubs reads that are not under test."""
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    class _Kept(CHSpanReader):
        def close(self):
            return None

    reader = _Kept.__new__(_Kept)
    reader._client = ch.http
    for name, value in returns.items():
        setattr(reader, name, lambda *_a, _value=value, **_kw: _value)
    return reader


# --------------------------------------------------------------------------- #
# Trace error analysis
# --------------------------------------------------------------------------- #
def test_error_analysis_spans_full_equal_inline_and_refused_when_killed(
    ch, monkeypatch
):
    from tracer.queries import error_analysis

    monkeypatch.setattr(error_analysis, "get_reader", lambda: _reader(ch))
    db = error_analysis.TraceErrorAnalysisDB()

    def inputs(project, state):
        with pinned_read_state(state):
            return {
                s.id: (s.input, s.output)
                for s in db.get_all_spans(T1, project_id=project)
            }

    compact = inputs(COMPACT, READY)
    assert compact == inputs(INLINE, NOT_READY)
    assert compact[_span_id("r1")][0] == CONV1[0]
    with pinned_read_state(KILLED), pytest.raises(TrajectoryContentUnavailable):
        db.get_all_spans(T1, project_id=COMPACT)
    # Inline rows are never refused, kill switch or not.
    assert inputs(INLINE, KILLED) == compact


# --------------------------------------------------------------------------- #
# Agent playground trace -> graph
# --------------------------------------------------------------------------- #
def test_trace_to_graph_full_equal_inline_and_refused_when_killed(ch, monkeypatch):
    from agent_playground.services import trace_to_graph

    monkeypatch.setattr(READER, lambda: _reader(ch))

    def read(project, state, trace):
        with pinned_read_state(state):
            return {
                s["id"]: s["input"]
                for s in trace_to_graph._legacy_spans_from_clickhouse(
                    trace, project_id=project
                )
            }

    for trace in (T1, T4):
        assert read(COMPACT, READY, trace) == read(INLINE, NOT_READY, trace)
    assert read(COMPACT, READY, T1)[_span_id("r1")] == json.loads(CONV1[0])
    for trace in (T1, T4):
        with pinned_read_state(KILLED), pytest.raises(TrajectoryContentUnavailable):
            trace_to_graph._legacy_spans_from_clickhouse(trace, project_id=COMPACT)


# --------------------------------------------------------------------------- #
# Trace scan clustering: root inputs embedded for success-trace matching
# --------------------------------------------------------------------------- #
class _ScanResults:
    def filter(self, **_kw):
        return self

    def values_list(self, *_fields):
        return [(T1, False), (T3, True), (T4, False)]


def test_scan_root_inputs_full_equal_inline_and_previews_skipped(ch, monkeypatch):
    from tracer.queries import scan_clustering

    monkeypatch.setattr(scan_clustering, "get_reader", lambda: _reader(ch))
    monkeypatch.setattr(scan_clustering.TraceScanResult, "objects", _ScanResults())

    def texts(project, state):
        with pinned_read_state(state):
            return {
                d.trace_id: d.input_text
                for d in scan_clustering.get_trace_input_data([T1, T3, T4], project)
            }

    compact = texts(COMPACT, READY)
    assert compact == texts(INLINE, NOT_READY)
    assert compact[T1] == CONV1[0] and compact[T3] == CONV3[0]
    # Killed: the compacted roots are skipped, the inline root still embeds.
    assert texts(COMPACT, KILLED) == {T4: compact[T4]}


# --------------------------------------------------------------------------- #
# Insights trace units
# --------------------------------------------------------------------------- #
def test_insights_units_full_equal_inline_and_unavailable_when_killed(
    ch, monkeypatch
):
    from ee.agenthub.insights import units

    monkeypatch.setattr(units, "retained_spans", lambda _pid, spans: list(spans))
    monkeypatch.setattr(units, "_user_labels", lambda _ids: {})
    monkeypatch.setattr(
        READER, lambda: _reader(ch, source_arrivals_by_trace_ids={})
    )

    def load(project, state):
        with pinned_read_state(state):
            return units.load_traces(project, [T1, T3, T4], read_steps=False)

    compact, inline = load(COMPACT, READY), load(INLINE, NOT_READY)
    assert {k: (u.content, u.output) for k, u in compact.items()} == {
        k: (u.content, u.output) for k, u in inline.items()
    }
    assert not any(u.content_unavailable for u in compact.values())
    assert "what is the weather" in compact[T1].content

    killed = load(COMPACT, KILLED)
    assert killed[T1].content_unavailable and killed[T1].content == ""
    assert killed[T3].content_unavailable and killed[T3].content == ""
    assert not killed[T4].content_unavailable
    assert killed[T4].content == compact[T4].content


# --------------------------------------------------------------------------- #
# Harness worker record
# --------------------------------------------------------------------------- #
def test_harness_worker_spans_full_or_marked_when_killed(ch):
    from simulate.services import harness_workers

    reader = _reader(ch)

    def records(project, state):
        with pinned_read_state(state):
            return {
                s.id: harness_workers._span_dict(s)
                for s in reader.list_by_trace_ids(
                    [T4], project_id=project, include_heavy=False
                )
            }

    compact = records(COMPACT, READY)
    assert compact == records(INLINE, NOT_READY)
    assert compact[_span_id("a2")]["input"] == CONV_MEDIA[0]

    killed = records(COMPACT, KILLED)
    assert killed[_span_id("a2")]["input"] == CONTENT_UNAVAILABLE_TEXT
    assert killed[_span_id("a2")]["content_unavailable"] == ["input"]
    # The inline tool call and the inline root are unchanged.
    for name in ("a1", "r4"):
        assert killed[_span_id(name)] == compact[_span_id(name)]
