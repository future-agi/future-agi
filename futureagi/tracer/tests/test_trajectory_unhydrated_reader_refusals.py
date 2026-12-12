"""Readers that serve span content without hydrating it refuse while the
trajectory store is readable in a scope that can hold compacted rows, before
any statement runs, and keep their statements unchanged otherwise.

- ``read_project_root_spans`` (root input, output and attributes) and
  ``read_trace_roots`` (root attributes) raise ``TraceDetailReadUnavailable``
  with ``trajectory_content_unsupported``.
- The public runs/traces content read raises ``ReadDeadlineExceeded``, which
  the public views answer 503, when inputs or outputs are selected.
- Collector tombstones copy the pointer columns of the span they replace once
  those columns exist.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.read_budget import (
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    trace_root_reads,
    trace_run_reads,
    trajectory_sql,
)
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS
from tracer.services.clickhouse.v2.trace_detail_reads import (
    PhysicalSpanIdentity,
    TraceDetailReadUnavailable,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TRAJECTORY_SPAN_COLUMNS,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    pinned_read_state,
)
from tracer.services.public_query import service as public_service
from tracer.services.public_query.builder import PublicObserveQueryBuilder

pytestmark = pytest.mark.unit

PROJECT_ID = "00000000-0000-0000-0000-0000000000a1"
TRACE_ID = "trace-1"
SPAN_ID = "span-1"
START_US = 1_700_000_000_000_000

READY = TrajectoryReadState.READY
KILLED = TrajectoryReadState.KILLED
NOT_READY = TrajectoryReadState.NOT_READY


class _Analytics:
    """Records every statement; answers each with the next queued result."""

    def __init__(self, *results):
        self.calls = []
        self._results = list(results)

    def execute_ch_query(self, query, params, **kwargs):
        self.calls.append((query, params))
        data = self._results.pop(0) if self._results else []
        return SimpleNamespace(data=data)


# --------------------------------------------------------------------------- #
# read_project_root_spans
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("state", "cause"),
    [(READY, "logical_root_spans_unsupported"), (KILLED, "kill_switch")],
)
def test_root_spans_refuse_in_a_compacted_scope_before_any_statement(state, cause):
    analytics = _Analytics()
    with (
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(True),
        pytest.raises(TraceDetailReadUnavailable) as caught,
    ):
        trace_run_reads.read_project_root_spans(
            analytics=analytics, project_id=PROJECT_ID, limit=10
        )

    assert caught.value.code == "trajectory_content_unsupported"
    assert isinstance(caught.value.__cause__, TrajectoryHydrationUnavailable)
    assert caught.value.__cause__.code == cause
    # The refusal is deterministic; the kill switch may be lifted.
    assert caught.value.__cause__.retryable is (state is KILLED)
    assert analytics.calls == []


@pytest.mark.parametrize(("state", "compacted"), [(NOT_READY, True), (READY, False)])
def test_root_spans_statement_is_unchanged_outside_a_compacted_scope(state, compacted):
    analytics = _Analytics([{"id": SPAN_ID}])
    with pinned_read_state(state), trajectory_sql.pinned_compacted_scope(compacted):
        rows = trace_run_reads.read_project_root_spans(
            analytics=analytics, project_id=PROJECT_ID, limit=10
        )
        expected = trace_run_reads.build_root_spans_query(
            project_id=PROJECT_ID, start=None, end=None, filters=(), limit=10
        )

    assert rows == [{"id": SPAN_ID}]
    assert analytics.calls == [expected]


def test_root_spans_read_state_failure_fails_closed(monkeypatch):
    def unavailable(source=None):
        raise TrajectoryHydrationUnavailable("trajectory_schema_partial_with_items")

    monkeypatch.setattr(trace_run_reads, "trajectory_read_state", unavailable)
    analytics = _Analytics()
    with pytest.raises(TraceDetailReadUnavailable) as caught:
        trace_run_reads.read_project_root_spans(
            analytics=analytics, project_id=PROJECT_ID, limit=10
        )

    assert caught.value.code == "trajectory_read_state_unavailable"
    assert analytics.calls == []


# --------------------------------------------------------------------------- #
# read_trace_roots
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("state", "cause"),
    [(READY, "logical_trace_roots_unsupported"), (KILLED, "kill_switch")],
)
def test_trace_roots_refuse_in_a_compacted_scope_before_any_statement(state, cause):
    analytics = _Analytics()
    with (
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(True),
        pytest.raises(TraceDetailReadUnavailable) as caught,
    ):
        trace_root_reads.read_trace_roots(
            analytics=analytics,
            project_ids=[PROJECT_ID],
            wanted=[(TRACE_ID, None)],
        )

    assert caught.value.code == "trajectory_content_unsupported"
    assert isinstance(caught.value.__cause__, TrajectoryHydrationUnavailable)
    assert caught.value.__cause__.code == cause
    assert analytics.calls == []


@pytest.mark.parametrize(("state", "compacted"), [(NOT_READY, True), (READY, False)])
def test_trace_roots_statements_are_unchanged_outside_a_compacted_scope(
    state, compacted
):
    summary = {
        "project_id": PROJECT_ID,
        "trace_id": TRACE_ID,
        "span_count": 1,
        "latest_version": 5,
        "recorded_roots": 0,
        "parentless_roots": 1,
        "first_parentless": (SPAN_ID, START_US),
    }
    root = {"project_id": PROJECT_ID, "trace_id": TRACE_ID, "id": SPAN_ID}
    analytics = _Analytics([summary], [root])
    identity = PhysicalSpanIdentity(
        project_id=PROJECT_ID,
        trace_id=TRACE_ID,
        span_id=SPAN_ID,
        start_time=datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=START_US),
    )
    with pinned_read_state(state), trajectory_sql.pinned_compacted_scope(compacted):
        found = trace_root_reads.read_trace_roots(
            analytics=analytics,
            project_ids=[PROJECT_ID],
            wanted=[(TRACE_ID, None)],
        )
        expected = [
            trace_root_reads.build_summary_query(
                project_ids=(PROJECT_ID,), trace_ids=(TRACE_ID,), roots=()
            ),
            trace_root_reads.build_root_content_query([identity]),
        ]

    assert found[TRACE_ID].root == root
    assert analytics.calls == expected


# --------------------------------------------------------------------------- #
# public runs/traces content
# --------------------------------------------------------------------------- #

_PAGE_ROWS = [{"trace_id": TRACE_ID, "id": SPAN_ID, "public_start_us": START_US}]


def _recording_execute(monkeypatch):
    calls = []

    def execute(query, params, deadline=None, *, max_result_rows=None):
        calls.append((query, params))
        return []

    monkeypatch.setattr(public_service, "_execute", execute)
    return calls


@pytest.mark.parametrize("fields", [("inputs",), ("outputs",), ("id", "inputs")])
@pytest.mark.parametrize(
    ("state", "cause"),
    [(READY, "logical_public_content_unsupported"), (KILLED, "kill_switch")],
)
def test_public_content_refuses_in_a_compacted_scope_as_a_503(
    monkeypatch, fields, state, cause
):
    calls = _recording_execute(monkeypatch)
    with (
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(True),
        pytest.raises(ReadDeadlineExceeded) as caught,
    ):
        builder = PublicObserveQueryBuilder(project_id=PROJECT_ID)
        public_service._content_map(builder, _PAGE_ROWS, fields)

    assert is_clickhouse_api_read_unavailable_error(caught.value)
    assert isinstance(caught.value.__cause__, TrajectoryHydrationUnavailable)
    assert caught.value.__cause__.code == cause
    assert calls == []


@pytest.mark.parametrize(
    ("state", "compacted", "fields"),
    [
        (NOT_READY, True, ("inputs", "outputs")),
        (READY, False, ("inputs", "outputs")),
        # The typed attribute maps are never compacted.
        (READY, True, ("attributes",)),
    ],
)
def test_public_content_statement_is_unchanged_when_it_may_be_read(
    monkeypatch, state, compacted, fields
):
    calls = _recording_execute(monkeypatch)
    with pinned_read_state(state), trajectory_sql.pinned_compacted_scope(compacted):
        builder = PublicObserveQueryBuilder(project_id=PROJECT_ID)
        public_service._content_map(builder, _PAGE_ROWS, fields)
        fresh = PublicObserveQueryBuilder(project_id=PROJECT_ID)
        expected = fresh.build_public_content([(TRACE_ID, SPAN_ID)])

    assert calls == [expected]


# --------------------------------------------------------------------------- #
# collector tombstones
# --------------------------------------------------------------------------- #


class _TombstoneAnalytics:
    def __init__(self, span_row):
        self.span_row = span_row
        self.queries = []

    def execute_ch_query(self, query, params, **kwargs):
        self.queries.append(query)
        if "keys" in params:
            data = [{"span_row": self.span_row, "span_version": 5}]
        else:
            data = [{"trace_id": TRACE_ID, "id": SPAN_ID, "span_version": 5}]
        return SimpleNamespace(data=data)


def _tombstone(monkeypatch, pointer_values):
    span_row = tuple(f"value-{i}" for i in range(len(CH_INSERT_COLUMNS)))
    analytics = _TombstoneAnalytics(span_row + pointer_values)
    inserts = []
    monkeypatch.setattr(
        collector_tombstones, "V2AnalyticsQueryService", lambda: analytics
    )
    monkeypatch.setattr(
        collector_tombstones.trace_writer,
        "insert_rows",
        lambda table, rows, column_names: inserts.append(
            (table, list(rows), list(column_names))
        ),
    )
    written = collector_tombstones.tombstone_spans(PROJECT_ID, [TRACE_ID], limit=10)
    return written, analytics.queries, inserts


@pytest.mark.parametrize("state", [READY, KILLED])
def test_tombstone_keeps_the_pointer_columns_once_they_exist(monkeypatch, state):
    pointer_values = (
        ["in-hash"],
        ["out-hash"],
        [],
        "scope-1",
        "items_v1",
        '{"v":2}',
    )
    with pinned_read_state(state):
        written, queries, inserts = _tombstone(monkeypatch, pointer_values)

    assert written == 1
    assert all(column in queries[-1] for column in TRAJECTORY_SPAN_COLUMNS)
    ((table, rows, columns),) = inserts
    assert table == "spans"
    assert columns == [*CH_INSERT_COLUMNS, *TRAJECTORY_SPAN_COLUMNS, "_version"]
    (row,) = rows
    assert row[CH_INSERT_COLUMNS.index("is_deleted")] == 1
    assert row[len(CH_INSERT_COLUMNS) : -1] == pointer_values


def test_tombstone_is_unchanged_while_not_ready(monkeypatch):
    with pinned_read_state(NOT_READY):
        written, queries, inserts = _tombstone(monkeypatch, ())

    assert written == 1
    assert not any(column in queries[-1] for column in TRAJECTORY_SPAN_COLUMNS)
    ((_table, rows, columns),) = inserts
    assert columns == list(collector_tombstones.SPAN_COLUMNS)
    assert len(rows[0]) == len(collector_tombstones.SPAN_COLUMNS)


def test_tombstone_without_a_read_state_is_still_written(monkeypatch):
    def unavailable(source=None):
        raise TrajectoryHydrationUnavailable("trajectory_schema_partial_with_items")

    monkeypatch.setattr(collector_tombstones, "trajectory_read_state", unavailable)
    written, _queries, inserts = _tombstone(monkeypatch, ())

    assert written == 1
    ((_table, _rows, columns),) = inserts
    assert columns == list(collector_tombstones.SPAN_COLUMNS)
