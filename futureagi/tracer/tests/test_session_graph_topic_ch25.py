"""The chart over a Sessions list opened from a topic, on real ClickHouse.

The list holds the topic's sessions; the chart over it is of the same ones.
Its request carries the topic (``insights_topic``), not their ids: a chart's
filters are kept with its snapshot and handed to a worker, which take 64
values at most. The reader puts the topic's units in its place, on the
request's own path (latency) and on the worker's (every other metric).
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse import exact_graph_reads as graphs
from tracer.services.clickhouse.exact_graph_reads import ExactGraphReadError
from tracer.services.clickhouse.session_graph import fetch_session_graph_ch
from tracer.services.topics import observe_filter
from tracer.services.topics import store as topics_store
from tracer.tests import test_exact_worker_server_cap_ch25 as _worker_cap
from tracer.tests import test_session_graph_inline_ch25 as _inline
from tracer.tests._topics import live, topic
from tracer.tests.test_exact_worker_server_cap_ch25 import (
    HI,
    LO,
    ORGANIZATION_ID,
    PROJECT_ID,
    _uid,
    _window,
)

store = _worker_cap.store
worker = _worker_cap.worker

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# More of the 300 seeded sessions than a filter may hold values (64).
IN_TOPIC = range(100)
UNRESOLVED = range(30)


@pytest.fixture
def refunds(db, organization, workspace):
    """The seeded project's topic, holding its first 100 sessions, of which
    the first 30 ended unresolved."""
    project = Project.objects.create(
        id=PROJECT_ID,
        name="Seeded in ClickHouse",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live(project)
    owner = topic(project, "Refunds")
    for index in IN_TOPIC:
        reading = topics_store.upsert_fact(
            project,
            "sessions",
            _uid("session", index),
            started_at=LO + timedelta(minutes=7 * index, seconds=index % 50),
            outcome="unresolved" if index in UNRESOLVED else "resolved",
        )
        topics_store.assign(
            project,
            "want",
            reading,
            str(owner.id),
            assigned_by="centroid",
            taxonomy_version=1,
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


def _chart(database, param, metric_id, *, hours):
    # Each chart its own window end, so none is served another's copy.
    filters = [_window(HI - timedelta(hours=hours)), _topic_filter(param)]
    with _inline._request_analytics(database) as analytics:
        return fetch_session_graph_ch(
            analytics=analytics,
            project_id=PROJECT_ID,
            filters=filters,
            interval="hour",
            req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
            organization_id=ORGANIZATION_ID,
            workspace_id=_inline.WORKSPACE_ID,
        )


def _sessions_an_hour(sessions):
    hours = Counter(
        (LO + timedelta(minutes=7 * index)).strftime("%Y-%m-%dT%H")
        for index in sessions
    )
    return dict(hours)


def _drawn(chart):
    return {
        point["timestamp"][:13]: point["primary_traffic"]
        for point in chart["data"]
        if point["primary_traffic"]
    }


@pytest.mark.parametrize("metric_id, hours", [("latency", 1), ("session_count", 2)])
def test_the_chart_is_of_the_topics_sessions(
    store, worker, monkeypatch, refunds, metric_id, hours
):
    ran = _inline._enqueue_runs_the_worker(worker, monkeypatch)

    chart = _chart(store.database, f"want:{refunds.id}", metric_id, hours=hours)

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == _sessions_an_hour(IN_TOPIC)
    # Latency is read on the request; a count goes to the worker, by the topic.
    assert len(ran) == (0 if metric_id == "latency" else 1)
    for call in ran:
        assert str(refunds.id) in str(call["identity"]["filters"])
        assert _uid("session", 0) not in str(call["identity"]["filters"])


def test_every_session_of_a_topic_past_the_lists_cap_is_drawn(
    store, worker, monkeypatch, refunds
):
    """The list holds a topic's newest 10,000 and pages back; a chart that
    stopped there would draw the days before them as empty. The 10,500 more
    are the topic's newest, with no trace in ClickHouse, so every bar drawn is
    of an older session. Their ids go beside the statement, not in it
    (``external_id_sets``)."""
    from tracer.models.topics import TopicAssignment, TopicSessionFact

    more = observe_filter.MAX_IDS + 500

    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    facts = TopicSessionFact.no_workspace_objects.bulk_create(
        TopicSessionFact(
            project_id=PROJECT_ID,
            unit="sessions",
            unit_id=_uid("no trace", index),
            started_at=LO + timedelta(hours=20, seconds=index),
        )
        for index in range(more)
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

    for metric_id, hours in (("latency", 5), ("session_count", 6)):
        chart = _chart(store.database, f"want:{refunds.id}", metric_id, hours=hours)
        assert chart["query_status"] == "complete", chart
        assert _drawn(chart) == _sessions_an_hour(IN_TOPIC)


def test_a_topic_with_more_sessions_than_a_chart_reads_draws_none(
    store, worker, monkeypatch, refunds
):
    """No chart, rather than one with days that look empty: it is refused
    before anything is read. Of one that is not known to be too large until
    its sessions are read the read fails, the page is told so, and the next
    ask is refused."""
    ran = _inline._enqueue_runs_the_worker(worker, monkeypatch)
    monkeypatch.setattr(observe_filter, "CHART_MAX_IDS", 99)
    param = f"want:{refunds.id}"

    for metric_id in ("latency", "session_count"):
        with pytest.raises(observe_filter.TopicTooLarge, match="more than 99"):
            _chart(store.database, param, metric_id, hours=6)
    assert ran == []

    refuse = observe_filter.refuse_too_large
    monkeypatch.setattr(observe_filter, "refuse_too_large", lambda *_: None)
    for metric_id, hours in (("latency", 7), ("session_count", 8)):
        chart = _chart(store.database, param, metric_id, hours=hours)
        assert chart["query_status"] != "complete", chart
        assert chart["query_refreshing"] is False, chart
        assert chart["query_refresh_failed"] is True, chart
        assert _drawn(chart) == {}
    assert len(ran) == 2
    monkeypatch.setattr(observe_filter, "refuse_too_large", refuse)
    with pytest.raises(observe_filter.TopicTooLarge):
        _chart(store.database, param, "session_count", hours=8)
    assert len(ran) == 2

    filters = [_window(HI), _topic_filter(param)]
    with pytest.raises(ExactGraphReadError, match="too many units"):
        graphs._with_topic_units(PROJECT_ID, filters, monotonic())


@pytest.mark.parametrize("reader", ["eval", "annotation"])
def test_an_eval_or_annotation_chart_reads_the_topics_sessions(
    monkeypatch, refunds, reader
):
    """Both select their sessions by the filters they hand on: the topic's
    are its 100 sessions' ids by then."""
    handed = {}

    class Read(Exception):
        pass

    def membership(**kwargs):
        handed.update(kwargs)
        raise Read

    named = SimpleNamespace(
        name="quality",
        type="numeric",
        eval_template=SimpleNamespace(config={"output": "SCORE"}, choices=[]),
    )
    found = SimpleNamespace(get=lambda **_kwargs: named)
    monkeypatch.setattr(graphs, "_session_trace_membership_sql", membership)
    monkeypatch.setattr(
        graphs.CustomEvalConfig.objects, "select_related", lambda *_args: found
    )
    monkeypatch.setattr(graphs, "get_annotation_labels_for_project", lambda _id: found)

    with pytest.raises(Read):
        getattr(graphs, f"read_exact_{reader}_graph")(
            analytics=SimpleNamespace(),
            project_id=PROJECT_ID,
            filters=[_window(HI), _topic_filter(f"want:{refunds.id}")],
            interval="hour",
            req_data_config={"id": str(refunds.id), "output_type": "SCORE"},
            observe_type="trace",
            aggregation_context="session",
        )

    ids = handed["filters"][-1]
    assert ids["column_id"] == "session_id"
    assert len(ids["filter_config"]["filter_value"]) == len(IN_TOPIC)


def test_a_slice_of_the_topic_narrows_the_chart(store, worker, monkeypatch, refunds):
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    param = f"want:{refunds.id};outcome=unresolved"

    chart = _chart(store.database, param, "session_count", hours=3)

    assert _drawn(chart) == _sessions_an_hour(UNRESOLVED)


def test_a_topic_that_is_gone_draws_nothing(store, worker, monkeypatch, refunds):
    """Never the whole project under the topic's snapshot."""
    _inline._enqueue_runs_the_worker(worker, monkeypatch)
    param = f"want:{refunds.id}"
    monkeypatch.setattr(observe_filter, "_topic_named", lambda *_args: None)

    chart = _chart(store.database, param, "session_count", hours=4)

    assert chart["query_status"] == "complete", chart
    assert _drawn(chart) == {}
