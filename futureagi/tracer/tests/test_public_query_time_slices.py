"""Public runs and traces pages read the nearest hours first.

The parts of a page are checked on their own, and, on a real ClickHouse, a
walk over every page is compared with one statement over the whole window:
same rows, same order, whatever the page size, with traces that have several
roots, corrected spans, deleted spans and roots that became children.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.public_query import service
from tracer.services.public_query.builder import (
    PublicObserveQueryBuilder,
    TimeSlice,
    _epoch_us,
)
from tracer.services.public_query.expression import Comparison
from tracer.services.public_query.fields import RUNS, TRACES, parse_order
from tracer.services.public_query.translator import compile_public_comparisons

HOUR = 3_600_000_000
PROJECT = uuid.uuid4()
START = datetime(2026, 11, 1, tzinfo=UTC)
END = START + timedelta(days=10)


def _builder(resource, comparisons=(), *, start=START, end=END):
    items = compile_public_comparisons(
        resource, list(comparisons), start_time=start, end_time=end
    )
    return PublicObserveQueryBuilder(project_id=str(PROJECT), filters=items)


def _slices(resource=RUNS, order=None, keyset=None, **kwargs):
    return _builder(resource, **kwargs).public_time_slices(
        order=parse_order(resource, order), keyset=keyset, roots_only=resource == TRACES
    )


# --------------------------------------------------------------------------- #
# The parts
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("resource", [RUNS, TRACES])
def test_newest_first_starts_at_the_end_of_the_window(resource):
    start, end = _epoch_us(START), _epoch_us(END)

    assert _slices(resource) == [
        TimeSlice(end - 2 * HOUR, end, True),
        TimeSlice(end - 14 * HOUR, end - 2 * HOUR, True),
        TimeSlice(end - 62 * HOUR, end - 14 * HOUR, True),
        TimeSlice(start, end - 62 * HOUR, False),
    ]


def test_oldest_first_starts_at_the_start_of_the_window():
    start, end = _epoch_us(START), _epoch_us(END)

    assert _slices(order="start_time") == [
        TimeSlice(start, start + 2 * HOUR, True),
        TimeSlice(start + 2 * HOUR, start + 14 * HOUR, True),
        TimeSlice(start + 14 * HOUR, start + 62 * HOUR, True),
        TimeSlice(start + 62 * HOUR, end, False),
    ]


@pytest.mark.parametrize("order", ["-start_time", "start_time"])
def test_parts_cover_an_uneven_window_once_and_meet_on_whole_hours(order):
    window = {
        "start": START + timedelta(minutes=10, microseconds=7),
        "end": END - timedelta(minutes=20),
    }
    parts = sorted(_slices(order=order, **window))

    assert parts[0].start_us == _epoch_us(window["start"])
    assert parts[-1].end_us == _epoch_us(window["end"])
    for older, newer in pairwise(parts):
        assert older.end_us == newer.start_us
        assert newer.start_us % HOUR == 0


def test_a_next_page_starts_at_the_hour_of_its_boundary():
    start = _epoch_us(START)
    boundary = start + 3 * HOUR + 5

    newest_first = _slices(keyset=(boundary, boundary, "t", "s", "llm", ""))
    oldest_first = _slices(
        order="start_time", keyset=(boundary, boundary, "t", "s", "llm", "")
    )

    assert newest_first == [
        TimeSlice(start + 2 * HOUR, start + 4 * HOUR, True),
        TimeSlice(start, start + 2 * HOUR, True),
    ]
    assert oldest_first[0] == TimeSlice(start + 3 * HOUR, start + 5 * HOUR, True)


def test_a_short_window_is_one_statement():
    assert _slices(end=START + timedelta(hours=2)) == [None]


@pytest.mark.parametrize("order", ["-latency", "cost", "name", "-total_tokens"])
def test_another_order_needs_the_whole_window(order):
    assert _slices(order=order) == [None]


def test_a_filter_with_a_subquery_is_not_repeated_for_each_part():
    by_model = [Comparison("eq", "model", "gpt-4o")]

    # The model of any run of the trace: a subquery over the window.
    assert _slices(TRACES, comparisons=by_model) == [None]
    # The run's own model: a predicate on the row.
    assert len(_slices(RUNS, comparisons=by_model)) == 4


# --------------------------------------------------------------------------- #
# The rows, on ClickHouse
# --------------------------------------------------------------------------- #


def _span(
    trace_id, start, *, name="run", parent="", version=1, deleted=0, span_id=None
):
    return {
        "project_id": PROJECT,
        "observation_type": "llm",
        "start_time": start,
        "trace_id": trace_id,
        "id": span_id or uuid.uuid4().hex[:16],
        "parent_span_id": parent,
        "name": name,
        "end_time": start + timedelta(milliseconds=5),
        "latency_ms": 5,
        "status": "OK",
        "cost": 0.001,
        "created_at": start,
        "is_deleted": deleted,
        "_version": version,
    }


TWO_ROOTS = str(uuid.uuid4())
CORRECTED = str(uuid.uuid4())
DELETED = str(uuid.uuid4())
REPARENTED = str(uuid.uuid4())
OUTSIDE_FIRST = str(uuid.uuid4())
# The first root of ``OUTSIDE_FIRST`` starts just before this window.
WINDOW_START = START + timedelta(minutes=10)


def _seed():
    """Rows by version: a later one replaces the row with its key."""
    first, second = [], []
    for hour in range(0, 240, 5):
        trace_id = str(uuid.uuid4())
        start = START + timedelta(hours=hour, minutes=17)
        first.append(_span(trace_id, start))
        first.append(_span(trace_id, start + timedelta(minutes=1), parent="root"))
    for minute in range(6):
        start = END - timedelta(minutes=30 - minute)
        first.append(_span(str(uuid.uuid4()), start))

    # Two roots: the trace is listed at the older one only.
    first.append(_span(TWO_ROOTS, START + timedelta(hours=30)))
    first.append(_span(TWO_ROOTS, END - timedelta(minutes=5)))
    # Its first root is outside the window, so the trace is not listed at all.
    first.append(_span(OUTSIDE_FIRST, START + timedelta(minutes=5)))
    first.append(_span(OUTSIDE_FIRST, END - timedelta(minutes=4)))

    at = START + timedelta(hours=100)
    first.append(_span(CORRECTED, at, name="old", span_id="c"))
    second.append(
        _span(CORRECTED, at + timedelta(minutes=9), name="new", version=2, span_id="c")
    )
    at = END - timedelta(minutes=3)
    first.append(_span(DELETED, at, span_id="d"))
    second.append(_span(DELETED, at, version=2, deleted=1, span_id="d"))
    first.append(_span(REPARENTED, at, span_id="r"))
    second.append(_span(REPARENTED, at, parent="p", version=2, span_id="r"))
    return first, second


@pytest.fixture(scope="module")
def owned_db():
    with _ch_test_owned_database("test_public_time_slices_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as client:
            client.execute("SYSTEM STOP MERGES spans")
            for rows in _seed():
                columns = ", ".join(rows[0])
                client.execute(f"INSERT INTO spans ({columns}) VALUES", rows)
            yield client


@pytest.fixture
def statements(owned_db, monkeypatch):
    """Runs the public statements on the owned database and records them."""
    sent = []

    def execute(query, params, deadline=None):
        sent.append(query)
        rows, columns = owned_db.execute(query, params, with_column_types=True)
        names = [name for name, _type in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]

    monkeypatch.setattr(service, "_execute", execute)
    return sent


def _page(resource, order, keyset, limit):
    return service._page_rows(
        _builder(resource, start=WINDOW_START),
        resource,
        order=order,
        keyset=keyset,
        limit=limit,
        deadline=ReadDeadline.start(60_000),
    )


def _identities(rows):
    return [(row["trace_id"], row["id"], row["name"]) for row in rows]


def _walk(resource, order, size):
    """Every row of the window, read ``size`` at a time."""
    rows, keyset = [], None
    while True:
        page = _page(resource, order, keyset, size + 1)
        rows.extend(page[:size])
        if len(page) <= size:
            return rows
        keyset = service._row_keyset(resource, page[size - 1])


@pytest.mark.integration
@pytest.mark.parametrize("size", [3, 25, 500])
@pytest.mark.parametrize("token", ["-start_time", "start_time"])
@pytest.mark.parametrize("resource", [RUNS, TRACES])
def test_a_walk_returns_what_one_statement_returns(statements, resource, token, size):
    order = parse_order(resource, token)
    builder = _builder(resource, start=WINDOW_START)
    build = (
        builder.build_public_traces_page
        if resource == TRACES
        else builder.build_public_runs_page
    )
    expected = service._execute(*build(order=order, keyset=None, limit=1000))

    walked = _walk(resource, order, size)

    assert _identities(walked) == _identities(expected)
    traces = [row["trace_id"] for row in walked]
    assert DELETED not in traces
    assert (CORRECTED, "c", "new") in _identities(walked)
    if resource == TRACES:
        assert len(traces) == len(set(traces))
        assert TWO_ROOTS in traces
        assert OUTSIDE_FIRST not in traces
        assert REPARENTED not in traces


@pytest.mark.integration
@pytest.mark.parametrize("resource", [RUNS, TRACES])
def test_a_page_the_newest_hours_fill_reads_only_those(statements, resource):
    order = parse_order(resource, None)

    rows = _page(resource, order, None, 4)

    assert len(rows) == 4
    assert len(statements) == 1


@pytest.mark.integration
def test_a_filtered_page_with_few_matches_reads_the_whole_window(statements):
    builder = _builder(RUNS, [Comparison("eq", "name", "new")], start=WINDOW_START)

    rows = service._page_rows(
        builder,
        RUNS,
        order=parse_order(RUNS, None),
        keyset=None,
        limit=10,
        deadline=ReadDeadline.start(60_000),
    )

    assert _identities(rows) == [(CORRECTED, "c", "new")]
    assert len(statements) == 4
