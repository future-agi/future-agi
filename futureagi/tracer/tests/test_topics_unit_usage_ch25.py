"""What a session cost, on a real ClickHouse: Topics and Reports read the
amount Observe's Sessions list shows, wherever the usage was recorded (on the
root, on the model call below it, on both), and never count one call twice."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2.query_builders.session_detail import (
    build_session_detail_aggregate_query,
)
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.services.topics import unit_data

# Postgres says which of the traces ClickHouse holds were deleted.
pytestmark = [pytest.mark.integration, pytest.mark.django_db]

START = datetime(2026, 11, 20, 12, tzinfo=UTC)
WINDOW = (START - timedelta(days=1), START + timedelta(days=1))
OPERATION = "gen_ai.operation.name"
UNKNOWN = {"fi.cost.kind": "unknown"}
SPAN = {
    "parent_span_id": "",
    "name": "chat",
    "observation_type": "chain",
    "status": "OK",
    "cost": 0.0,
    "total_tokens": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "attrs_string": {},
    "is_deleted": 0,
    "_version": 1,
}
USED = {
    "cost": 0.25,
    "total_tokens": 193,
    "prompt_tokens": 190,
    "completion_tokens": 3,
}


def root(**fields):
    return {**SPAN, "id": "root", **fields}


def call(n=1, **fields):
    """A model call below the root."""
    return {
        **SPAN,
        "id": f"call-{n}",
        "parent_span_id": "root",
        "name": "request",
        "observation_type": "llm",
        **USED,
        **fields,
    }


# Each shape as its traces, each trace as its spans, with what the session cost
# and its tokens.
SHAPES = {
    "on the root only": ([[root(**USED)]], 0.25, 193),
    "on the model call only": ([[root(), call()]], 0.25, 193),
    "on two calls of one trace": ([[root(), call(), call(2, cost=0.5)]], 0.75, 386),
    "on both, the root a summary of its calls": (
        [
            [
                root(
                    **USED,
                    observation_type="agent",
                    attrs_string={OPERATION: "invoke_agent"},
                ),
                call(),
            ]
        ],
        0.25,
        193,
    ),
    "on both, the summary said not to count": (
        [[root(**USED, attrs_string={"fi.usage.contribution": "none"}), call()]],
        0.25,
        193,
    ),
    "a turn of each": ([[root(**USED)], [root(), call()]], 0.5, 386),
    "on neither": ([[root()]], 0.0, 0),
    "a call with no known price": (
        [[root(), call(cost=0.0, attrs_string=UNKNOWN)], [root(), call()]],
        None,
        386,
    ),
}


@pytest.fixture(scope="module")
def store():
    with _ch_test_owned_database("test_topics_unit_usage_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            client.command("SYSTEM STOP MERGES spans")
            yield client
        finally:
            client.close()


@pytest.fixture
def reader(store, monkeypatch):
    reading = CHSpanReader.__new__(CHSpanReader)
    reading._client = store

    @contextmanager
    def get_reader():
        yield reading

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", get_reader)
    return reading


def seed(store, project, session, traces, **every) -> list[str]:
    """The session's traces, each span a row of its own insert."""
    ids = []
    for index, spans in enumerate(traces):
        trace_id = str(uuid.uuid4())
        ids.append(trace_id)
        for offset, span in enumerate(spans):
            start = START + timedelta(minutes=index, seconds=offset)
            row = {
                "project_id": uuid.UUID(project),
                "service_name": "svc",
                "start_time": start,
                "end_time": start + timedelta(seconds=1),
                "trace_id": trace_id,
                "trace_session_id": uuid.UUID(session),
                "input": "hello",
                "output": "hi",
                **span,
                **every,
            }
            store.insert("spans", [list(row.values())], column_names=list(row))
    return ids


def ids():
    return str(uuid.uuid4()), str(uuid.uuid4())


def rows_of(store, built):
    result = store.query(built[0], parameters=built[1])
    return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


def in_sessions_list(store, project, session) -> dict:
    """The session's row as Observe's Sessions list reads it."""
    dates = [WINDOW[0].isoformat(), WINDOW[1].isoformat()]
    within = {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": dates,
        },
    }
    builder = SessionListQueryBuilderV2(project_id=project, filters=[within])
    built = builder.build_page_hydration_query([session])
    (row,) = [r for r in rows_of(store, built) if str(r["session_id"]) == session]
    return row


def same(amount, other) -> bool:
    if amount is None or other is None:
        return amount is other
    return amount == pytest.approx(other, abs=1e-9)


@pytest.mark.parametrize("shape", SHAPES)
def test_a_session_costs_what_the_sessions_list_says(store, reader, shape):
    traces, cost, tokens = SHAPES[shape]
    project, session = ids()
    seed(store, project, session, traces)
    listed = in_sessions_list(store, project, session)
    assert same(listed["total_cost"], cost) and listed["total_tokens"] == tokens

    kept = unit_data.metrics_for_units(project, "sessions", [session], WINDOW)[session]
    assert same(kept["cost_usd"], listed["total_cost"])
    assert kept["tokens"] == listed["total_tokens"]
    # The session's own page agrees, so no surface disagrees with another.
    (detail,) = rows_of(
        store, build_session_detail_aggregate_query(project, (session,))
    )
    assert same(kept["cost_usd"], detail["total_cost"])


@pytest.mark.parametrize("shape", SHAPES)
def test_a_report_costs_a_session_the_same(store, reader, shape, monkeypatch):
    units = pytest.importorskip("ee.agenthub.insights.units")
    monkeypatch.setattr(units, "retained_spans", lambda project_id, spans: spans)
    traces, cost, tokens = SHAPES[shape]
    project, session = ids()
    trace_ids = seed(store, project, session, traces)

    found = units.load_units("sessions", project, [session], keep_empty=True)
    metrics = found[session].metrics
    assert same(metrics["cost"], cost) and metrics["tokens"] == tokens

    by_trace = units.load_units("traces", project, trace_ids, keep_empty=True)
    costs = [by_trace[t].metrics["cost"] for t in trace_ids]
    assert same(None if None in costs else sum(costs), cost)
    assert sum(by_trace[t].metrics["tokens"] for t in trace_ids) == tokens


def test_a_trace_costs_all_of_its_spans(store, reader):
    project, session = ids()
    (trace_id,) = seed(store, project, session, SHAPES["on the model call only"][0])
    kept = unit_data.metrics_for_units(project, "traces", [trace_id], WINDOW)
    assert same(kept[trace_id]["cost_usd"], 0.25)
    assert kept[trace_id]["tokens"] == 193


def test_an_error_on_the_way_is_one_whichever_span_failed(store, reader, monkeypatch):
    """A failed tool below a reply that did not fail is in Error Feed: its turn
    counts once, however many of its spans the failure reached."""
    units = pytest.importorskip("ee.agenthub.insights.units")
    monkeypatch.setattr(units, "retained_spans", lambda project_id, spans: spans)
    project, session = ids()
    failed = {"status": "ERROR", "observation_type": "tool"}
    trace_ids = seed(
        store,
        project,
        session,
        [
            [root(), call(cost=0, **failed), call(2, cost=0, **failed)],
            [root(status="ERROR"), call()],
            [root(), call()],
        ],
    )
    kept = unit_data.metrics_for_units(project, "sessions", [session], WINDOW)[session]
    assert kept["error_count"] == 2 and kept["turns"] == 3
    by_trace = unit_data.metrics_for_units(project, "traces", trace_ids, WINDOW)
    assert [by_trace[t]["error_count"] for t in trace_ids] == [1, 1, 0]
    found = units.load_units("sessions", project, [session], keep_empty=True)
    assert found[session].metrics["errors"] == 2


def test_only_the_newest_version_of_a_span_counts(store, reader):
    project, session = ids()
    (trace_id,) = seed(store, project, session, [[root(), call(), call(2)]])
    # The first call is priced again, the second deleted.
    for span in (call(cost=0.1, _version=2), call(2, is_deleted=1, _version=2)):
        offset = int(span["id"][-1])
        start = START + timedelta(seconds=offset)
        row = {
            "project_id": uuid.UUID(project),
            "service_name": "svc",
            "start_time": start,
            "trace_id": trace_id,
            "trace_session_id": uuid.UUID(session),
            **span,
        }
        store.insert("spans", [list(row.values())], column_names=list(row))
    assert same(in_sessions_list(store, project, session)["total_cost"], 0.1)
    for unit, unit_id in (("sessions", session), ("traces", trace_id)):
        kept = unit_data.metrics_for_units(project, unit, [unit_id], WINDOW)[unit_id]
        assert same(kept["cost_usd"], 0.1), unit


def test_a_bound_on_the_days_read_leaves_no_span_of_theirs_out(store, reader):
    """From the day before its first root on, a unit's usage is what it is
    without a bound: a call below the root timed by another clock, and a call
    of a later day, are in it. An older day is not read."""
    project, session = ids()
    trace_id = str(uuid.uuid4())
    for span, start in (
        (root(), START),
        (call(), START - timedelta(hours=11)),
        (call(2), START + timedelta(days=3)),
        # Priced again: both versions are of the same hour.
        (call(2, cost=0.5, _version=2), START + timedelta(days=3)),
        (call(3, cost=9), START - timedelta(days=5)),
    ):
        row = {
            "project_id": uuid.UUID(project),
            "service_name": "svc",
            "start_time": start,
            "trace_id": trace_id,
            "trace_session_id": uuid.UUID(session),
            **span,
        }
        store.insert("spans", [list(row.values())], column_names=list(row))
    since = START - unit_data.USAGE_SLACK
    for read, unit_id in (
        (reader.usage_by_session_ids, session),
        (reader.usage_by_trace_ids, trace_id),
    ):
        whole = read([unit_id], project_id=project)[unit_id].cost
        used = read([unit_id], project_id=project, since=since)[unit_id].cost
        assert same(whole, 9.75) and same(used, 0.75)
        naive = since.replace(tzinfo=None)
        assert read([unit_id], project_id=project, since=naive)[unit_id].cost == used


def test_a_session_asked_for_by_its_old_id_counts_its_new_spans(store, reader):
    project, old = ids()
    new = str(uuid.uuid4())
    seed(store, project, old, SHAPES["on the model call only"][0])
    seed(store, project, new, SHAPES["on the root only"][0])
    store.insert(
        "trace_session_id_remap",
        [[uuid.UUID(old), uuid.UUID(new)]],
        column_names=["old_id", "new_id"],
    )
    used = reader.usage_by_session_ids([old, new], project_id=project)
    assert same(used[old].cost, 0.5) and used[old] == used[new]


def test_another_projects_spans_never_count(store, reader):
    project, session = ids()
    other = str(uuid.uuid4())
    (trace_id,) = seed(store, project, session, SHAPES["on the root only"][0])
    seed(store, other, session, [[root(**USED), call()]])
    store.command(
        "INSERT INTO spans (project_id, observation_type, service_name, start_time,"
        " trace_id, id, cost, _version) VALUES"
        f" ('{other}', 'llm', 'svc', '2026-11-20 12:00:00', '{trace_id}', 'x', 9, 1)"
    )
    assert same(
        reader.usage_by_session_ids([session], project_id=project)[session].cost, 0.25
    )
    assert same(
        reader.usage_by_trace_ids([trace_id], project_id=project)[trace_id].cost, 0.25
    )


def test_a_trace_ran_on_the_model_of_its_calls(store, reader):
    """The root names none; of several models the one that took the most tokens
    is the trace's, by each span's newest version. A deleted call, a trace of
    another project and a trace that names no model say nothing."""
    project, session = ids()
    several, single, none = seed(
        store,
        project,
        session,
        [
            [
                root(),
                call(model="small", total_tokens=10),
                call(2, model="small", total_tokens=10),
                call(3, model="big", total_tokens=900),
                call(4, model="gone", total_tokens=9000, is_deleted=1),
            ],
            [root(model="old"), root(model="new", _version=2)],
            [root()],
        ],
    )
    seed(store, str(uuid.uuid4()), session, [[root(model="theirs")]])

    assert reader.models_by_trace_ids([several, single, none], project_id=project) == {
        several: "big",
        single: "new",
    }
    assert reader.models_by_trace_ids([several], project_id=str(uuid.uuid4())) == {}
    assert reader.models_by_trace_ids([], project_id=project) == {}


def test_an_id_that_is_no_session_is_left_out(store, reader):
    project, session = ids()
    assert reader.usage_by_session_ids([session, "s1"], project_id=project) == {}
    assert reader.usage_by_trace_ids([], project_id=project) == {}
