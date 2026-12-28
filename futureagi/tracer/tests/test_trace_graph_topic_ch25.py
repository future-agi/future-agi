"""The charts over a Trace list opened from a topic, on real ClickHouse.

Projects read by traces (voice agents, coding agents) open a topic in Observe's
Trace tab. What stands over that list, the chart, the Agent graph or the Agent
path, is of the topic's own traces, as ``test_session_graph_topic_ch25`` shows
for the Sessions list: the request carries the topic (``insights_topic``) and
the reader puts the topic's units in its place, on the request's own path and
on the worker's.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse import exact_graph_reads as graphs
from tracer.services.clickhouse import skill_graph
from tracer.services.clickhouse.bounded_graph_reads import BoundedGraphReadError
from tracer.services.clickhouse.graph_dispatch import (
    fetch_agent_graph_ch,
    fetch_system_metric_graph_ch,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    TRACE_SIMULATION_EXCLUSION_FILTER,
)
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VOICE_CALL_ROOT_FILTER,
)
from tracer.services.topics import observe_filter
from tracer.services.topics import store as topics_store
from tracer.tests import test_exact_worker_server_cap_ch25 as _worker_cap
from tracer.tests import test_session_graph_inline_ch25 as _inline
from tracer.tests._topics import live, topic
from tracer.tests.test_exact_worker_server_cap_ch25 import (
    _COLUMNS,
    HI,
    LO,
    ORGANIZATION_ID,
    PROJECT_ID,
    _uid,
    _window,
)

worker = _worker_cap.worker
_seeded = _worker_cap.store

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# Of the 900 seeded traces (three a session, each a root with two children),
# more than a filter may hold values (64): the first trace of 100 sessions.
IN_TOPIC = range(100)
UNRESOLVED = range(30)
# Calls: traces whose root is a conversation. The topic holds the first 12.
CALLS = range(20)
CALLS_IN_TOPIC = range(12)


def _call_start(index):
    return LO + timedelta(hours=3, minutes=9 * index)


@pytest.fixture(scope="module")
def store(_seeded):
    _seeded.client.execute(
        f"INSERT INTO spans ({', '.join(_COLUMNS)}) VALUES",
        [
            (
                uuid.UUID(PROJECT_ID),
                "conversation",
                _call_start(index),
                _call_start(index) + timedelta(seconds=40),
                _uid("call", index),
                _uid("call root", index),
                "",
                "call",
                40_000,
                "OK",
                None,
                0,
                1,
            )
            for index in CALLS
        ],
    )
    return _seeded


def _reading(project, owner, unit, unit_id, started_at, outcome="resolved"):
    reading = topics_store.upsert_fact(
        project, unit, unit_id, started_at=started_at, outcome=outcome
    )
    topics_store.assign(
        project,
        "want",
        reading,
        str(owner.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )


def _started(session):
    return LO + timedelta(minutes=7 * session, seconds=session % 50)


@pytest.fixture
def seeded_project(db, organization, workspace):
    return Project.objects.create(
        id=PROJECT_ID,
        name="Seeded in ClickHouse",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def refunds(seeded_project):
    """The topic of a project read by traces: 100 traces, the first 30 of them
    unresolved, and 12 calls."""
    live(seeded_project, unit="traces")
    owner = topic(seeded_project, "Refunds")
    for index in IN_TOPIC:
        _reading(
            seeded_project,
            owner,
            "traces",
            _uid("trace", index, 0),
            _started(index),
            "unresolved" if index in UNRESOLVED else "resolved",
        )
    for index in CALLS_IN_TOPIC:
        _reading(
            seeded_project, owner, "traces", _uid("call", index), _call_start(index)
        )
    return owner


def _topic_filter(param):
    return {
        "column_id": "insights_topic",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": param,
        },
    }


def _chart(database, param, metric_id, *, hours, voice=False, refresh=False):
    """The chart as the view asks for it. Each its own window end, so none is
    served another's copy."""
    filters = [
        _window(HI - timedelta(hours=hours)),
        _topic_filter(param),
        VOICE_CALL_ROOT_FILTER if voice else TRACE_SIMULATION_EXCLUSION_FILTER,
    ]
    with _inline._request_analytics(database) as analytics:
        return fetch_system_metric_graph_ch(
            analytics=analytics,
            project_id=PROJECT_ID,
            filters=filters,
            interval="hour",
            metric_id=metric_id,
            observe_type="trace",
            refresh=refresh,
            organization_id=ORGANIZATION_ID,
            workspace_id=_inline.WORKSPACE_ID,
        )


def _an_hour(starts):
    return dict(Counter(start.strftime("%Y-%m-%dT%H") for start in starts))


def _drawn(chart):
    return {
        point["timestamp"][:13]: point["primary_traffic"]
        for point in chart["data"]
        if point["primary_traffic"]
    }


TOPIC_STARTS = [_started(index) for index in IN_TOPIC] + [
    _call_start(index) for index in CALLS_IN_TOPIC
]
EVERY_START = [
    _started(session) + timedelta(minutes=trace)
    for session in range(300)
    for trace in range(3)
] + [_call_start(index) for index in CALLS]


@pytest.mark.parametrize("metric_id", ["traffic", "latency", "cost", "tokens"])
def test_the_bars_count_traces_whatever_the_line_shows(
    store, worker, monkeypatch, metric_id
):
    """Each seeded trace holds three spans. The bars are the traces that began
    in the hour, with the line's metric read from spans or from the hourly
    states, and an hour in which nothing ran has no average."""
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    filters = [_window(HI)]

    with _inline._request_analytics(store.database) as analytics:
        chart = fetch_system_metric_graph_ch(
            analytics=analytics,
            project_id=PROJECT_ID,
            filters=filters,
            interval="hour",
            metric_id=metric_id,
            observe_type="trace",
            organization_id=ORGANIZATION_ID,
            workspace_id=_inline.WORKSPACE_ID,
        )

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == _an_hour(EVERY_START)
    # The window ends at the midnight that begins the next day.
    assert len(chart["data"]) == 48
    quiet = [one["value"] for one in chart["data"] if not one["primary_traffic"]]
    is_average = metric_id in {"latency", "cost"}
    assert quiet and set(quiet) == {None if is_average else 0}


@pytest.mark.parametrize("metric_id", ["traffic", "latency", "cost", "tokens"])
def test_the_bars_beside_dates_left_out_count_traces(
    store, worker, monkeypatch, metric_id
):
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    out, back = LO + timedelta(hours=10), LO + timedelta(hours=12)
    left_out = _window(HI)
    left_out["filter_config"].update(
        filter_op="not_between", filter_value=[out.isoformat(), back.isoformat()]
    )

    with _inline._request_analytics(store.database) as analytics:
        chart = fetch_system_metric_graph_ch(
            analytics=analytics,
            project_id=PROJECT_ID,
            filters=[_window(HI), left_out],
            interval="hour",
            metric_id=metric_id,
            observe_type="trace",
            organization_id=ORGANIZATION_ID,
            workspace_id=_inline.WORKSPACE_ID,
        )

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == _an_hour(
        start for start in EVERY_START if not out <= start < back
    )


@pytest.mark.parametrize("metric_id", ["traffic", "latency", "cost", "tokens"])
def test_the_bars_of_a_filtered_chart_count_traces(
    store, worker, monkeypatch, refunds, metric_id
):
    _inline._enqueue_runs_the_worker(worker, monkeypatch)

    chart = _chart(store.database, f"want:{refunds.id}", metric_id, hours=9)

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == _an_hour(TOPIC_STARTS)


def test_the_line_stands_where_the_traces_cannot_be_counted(store, worker, monkeypatch):
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    with _inline._request_analytics(store.database) as analytics:
        read = analytics.execute_ch_query

        def no_count(query, *args, **kwargs):
            if "uniqExact(trace_id)" in query:
                raise TimeoutError("out of time")
            return read(query, *args, **kwargs)

        monkeypatch.setattr(analytics, "execute_ch_query", no_count)
        chart = fetch_system_metric_graph_ch(
            analytics=analytics,
            project_id=PROJECT_ID,
            filters=[_window(HI)],
            interval="hour",
            metric_id="error_rate",
            observe_type="trace",
        )

    assert chart["query_status"] == "complete", chart
    assert {point["primary_traffic"] for point in chart["data"]} == {None}
    assert {0, None} == {point["value"] for point in chart["data"]}


@pytest.mark.parametrize("on_the_worker", [False, True])
def test_the_chart_is_of_the_topics_traces(
    store, worker, monkeypatch, refunds, on_the_worker
):
    ran = _inline._enqueue_runs_the_worker(worker, monkeypatch)

    chart = _chart(
        store.database,
        f"want:{refunds.id}",
        "traffic",
        hours=1,
        refresh=on_the_worker,
    )

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == _an_hour(TOPIC_STARTS)
    # The snapshot is kept, and the worker asked for it, by the topic.
    assert len(ran) == (1 if on_the_worker else 0)
    for call in ran:
        assert str(refunds.id) in str(call["identity"]["filters"])
        assert _uid("trace", 0, 0) not in str(call["identity"]["filters"])


def test_a_voice_chart_is_of_the_topics_calls(store, worker, monkeypatch, refunds):
    _inline._enqueue_runs_the_worker(worker, monkeypatch)

    chart = _chart(store.database, f"want:{refunds.id}", "latency", hours=2, voice=True)

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == _an_hour(_call_start(index) for index in CALLS_IN_TOPIC)


def test_a_slice_of_the_topic_narrows_the_chart(store, worker, monkeypatch, refunds):
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    param = f"want:{refunds.id};outcome=unresolved"

    chart = _chart(store.database, param, "traffic", hours=3)

    assert _drawn(chart) == _an_hour(_started(index) for index in UNRESOLVED)


def test_a_project_read_by_sessions_draws_the_topics_sessions_traces(
    store, worker, monkeypatch, seeded_project
):
    """Its Trace tab can be narrowed to a topic too: to the traces of the
    topic's sessions, three each."""
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    live(seeded_project)
    owner = topic(seeded_project, "Refunds")
    for index in IN_TOPIC:
        _reading(
            seeded_project, owner, "sessions", _uid("session", index), _started(index)
        )

    chart = _chart(store.database, f"want:{owner.id}", "traffic", hours=4)

    assert chart["query_status"] == "complete", chart
    assert sum(_drawn(chart).values()) == 3 * len(IN_TOPIC)


def test_every_trace_of_a_topic_past_the_lists_cap_is_drawn(
    store, worker, monkeypatch, refunds
):
    """The Trace list holds a topic's newest 1,500. The 10,500 more here are
    the topic's newest, with no trace in ClickHouse, so every bar drawn is of an
    older one. Their ids go beside the statement, not in it
    (``external_id_sets``)."""
    from tracer.models.topics import TopicAssignment, TopicSessionFact

    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    facts = TopicSessionFact.no_workspace_objects.bulk_create(
        TopicSessionFact(
            project_id=PROJECT_ID,
            unit="traces",
            unit_id=_uid("no trace", index),
            started_at=LO + timedelta(hours=20, seconds=index),
        )
        for index in range(observe_filter.MAX_IDS + 500)
    )
    TopicAssignment.no_workspace_objects.bulk_create(
        TopicAssignment(
            project_id=PROJECT_ID,
            lens="want",
            fact=fact,
            unit_id=fact.unit_id,
            started_at=fact.started_at,
            topic=refunds,
            assigned_by="centroid",
            taxonomy_version=1,
        )
        for fact in facts
    )
    param = f"want:{refunds.id}"

    # Cost reads the latest version of each span, by a statement of its own.
    for metric_id, hours in (("traffic", 5), ("cost", 6)):
        chart = _chart(store.database, param, metric_id, hours=hours)
        assert chart["query_status"] == "complete", chart
        drawn = Counter(_an_hour([_started(i) for i in IN_TOPIC]))
        drawn.update(_an_hour(_call_start(i) for i in CALLS_IN_TOPIC))
        assert _drawn(chart) == dict(drawn)
    assert _spans_in_agent_graph(param) == {
        "root": len(IN_TOPIC),
        "child": 2 * len(IN_TOPIC),
        "call": len(CALLS_IN_TOPIC),
    }


def test_a_topic_that_is_gone_draws_nothing(store, worker, monkeypatch, refunds):
    """Never the whole project under the topic's snapshot."""
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    monkeypatch.setattr(observe_filter, "_topic_named", lambda *_args: None)

    chart = _chart(store.database, f"want:{refunds.id}", "traffic", hours=7)

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == {}


def test_a_topic_with_more_traces_than_a_chart_reads_draws_none(
    store, worker, monkeypatch, refunds
):
    ran = _inline._enqueue_runs_the_worker(worker, monkeypatch)
    monkeypatch.setattr(observe_filter, "CHART_MAX_IDS", 99)

    with pytest.raises(observe_filter.TopicTooLarge, match="more than 99"):
        _chart(store.database, f"want:{refunds.id}", "traffic", hours=8)
    assert ran == []

    # One that grew too large since that was looked at fails, and says so.
    monkeypatch.setattr(observe_filter, "refuse_too_large", lambda *_: None)
    chart = _chart(store.database, f"want:{refunds.id}", "traffic", hours=8)

    assert chart["query_status"] != "complete", chart
    assert chart["query_refresh_failed"] is True, chart
    assert _drawn(chart) == {}


def test_the_agent_graph_is_of_the_topics_traces(store, worker, monkeypatch, refunds):
    ran = _inline._enqueue_runs_the_worker(worker, monkeypatch)

    graph = fetch_agent_graph_ch(
        project_id=PROJECT_ID,
        filters=[_window(HI), _topic_filter(f"want:{refunds.id}")],
        organization_id=ORGANIZATION_ID,
        workspace_id=_inline.WORKSPACE_ID,
    )

    assert graph["query_status"] == "complete", graph
    assert {node["name"]: node["span_count"] for node in graph["nodes"]} == {
        "root": len(IN_TOPIC),
        "child": 2 * len(IN_TOPIC),
        "call": len(CALLS_IN_TOPIC),
    }
    assert len(ran) == 1


def _spans_in_agent_graph(param, *more, until=HI):
    graph = fetch_agent_graph_ch(
        project_id=PROJECT_ID,
        filters=[_window(until), _topic_filter(param), *more],
        organization_id=ORGANIZATION_ID,
        workspace_id=_inline.WORKSPACE_ID,
    )
    assert graph["query_status"] == "complete", graph
    return {node["name"]: node["span_count"] for node in graph["nodes"]}


def test_the_agent_graph_of_a_topic_keeps_the_lists_other_filters(
    store, worker, monkeypatch, refunds
):
    """Of the topic's traces, those with a child: no call has one."""
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    has_a_child = {
        "column_id": "span_name",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "child",
        },
    }

    drawn = _spans_in_agent_graph(f"want:{refunds.id}", has_a_child)

    assert drawn == {"root": len(IN_TOPIC), "child": 2 * len(IN_TOPIC)}


def test_the_agent_graph_of_sessions_draws_spans_that_name_none(
    store, worker, monkeypatch, seeded_project
):
    """A session's id may be on a trace's root alone: its other spans in the
    period are drawn all the same."""
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    live(seeded_project)
    owner = topic(seeded_project, "Refunds")
    until = HI - timedelta(hours=9)
    rows = []
    for index in range(4):
        start = until - timedelta(minutes=10 * (index + 1))
        session, root = _uid("lone session", index), _uid("lone root", index)
        _reading(seeded_project, owner, "sessions", session, start)
        for kind, span, parent, name, begins, sid in (
            ("chain", root, "", "lone root", start, uuid.UUID(session)),
            ("llm", _uid("near", index), root, "near", start, None),
            ("llm", _uid("late", index), root, "late", until, None),
        ):
            ends = begins + timedelta(seconds=1)
            rows.append(
                (uuid.UUID(PROJECT_ID), kind, begins, ends, _uid("lone", index))
                + (span, parent, name, 1000, "OK", sid, 0, 1)
            )
    store.client.execute(f"INSERT INTO spans ({', '.join(_COLUMNS)}) VALUES", rows)

    drawn = _spans_in_agent_graph(f"want:{owner.id}", until=until)

    assert drawn == {"lone root": 4, "near": 4}


class _Handed(Exception):
    pass


@pytest.mark.parametrize(
    "reader, compiler",
    [
        ("eval", "EvalMetricsQueryBuilderV2"),
        ("annotation", "_compile_membership_filter"),
    ],
)
def test_an_eval_or_annotation_chart_reads_the_topics_traces(
    monkeypatch, refunds, reader, compiler
):
    """Both select their traces by the filters they hand on: the topic's are
    its traces' ids by then."""
    handed = {}

    def compile_(**kwargs):
        handed.update(kwargs)
        raise _Handed

    named = SimpleNamespace(
        name="quality",
        type="numeric",
        eval_template=SimpleNamespace(config={"output": "SCORE"}, choices=[]),
    )
    found = SimpleNamespace(get=lambda **_kwargs: named)
    monkeypatch.setattr(graphs, compiler, compile_)
    monkeypatch.setattr(
        graphs.CustomEvalConfig.objects, "select_related", lambda *_args: found
    )
    monkeypatch.setattr(graphs, "get_annotation_labels_for_project", lambda _id: found)

    with pytest.raises(_Handed):
        getattr(graphs, f"read_exact_{reader}_graph")(
            analytics=SimpleNamespace(),
            project_id=PROJECT_ID,
            filters=[_window(HI), _topic_filter(f"want:{refunds.id}")],
            interval="hour",
            req_data_config={"id": str(refunds.id), "output_type": "SCORE"},
            observe_type="trace",
        )

    ids = handed["filters"][-1]
    assert ids["column_id"] == "trace_id"
    assert len(ids["filter_config"]["filter_value"]) == len(TOPIC_STARTS)


def _split(refunds):
    return skill_graph.fetch_skill_version_graph(
        analytics=SimpleNamespace(),
        project_id=PROJECT_ID,
        organization_id=ORGANIZATION_ID,
        workspace_id=_inline.WORKSPACE_ID,
        filters=[_window(HI), _topic_filter(f"want:{refunds.id}")],
        interval="hour",
        metric_id="traffic",
        timeout_ms=3000,
        refresh=True,
    )


def test_a_split_by_skill_version_reads_the_topics_traces(monkeypatch, refunds):
    handed = {}

    def build(**kwargs):
        handed.update(kwargs)
        raise _Handed

    monkeypatch.setattr(skill_graph, "TimeSeriesQueryBuilder", build)

    with pytest.raises(_Handed):
        _split(refunds)

    ids = handed["filters"][-1]
    assert ids["column_id"] == "trace_id"
    assert len(ids["filter_config"]["filter_value"]) == len(TOPIC_STARTS)


def test_a_split_of_a_topic_too_large_to_chart_is_refused(monkeypatch, refunds):
    """In the words of every chart of it. One that grew too large since that was
    looked at is a graph that cannot be read (503), not a server error."""
    monkeypatch.setattr(observe_filter, "CHART_MAX_IDS", 99)

    with pytest.raises(observe_filter.TopicTooLarge, match="more than 99"):
        _split(refunds)

    monkeypatch.setattr(observe_filter, "refuse_too_large", lambda *_: None)
    with pytest.raises(BoundedGraphReadError) as refused:
        _split(refunds)

    assert refused.value.error_code == "read_budget_exceeded"
