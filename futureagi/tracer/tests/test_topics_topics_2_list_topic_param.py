"""The topic filter on the session and trace lists (E58).

The list query serializers reject unknown fields (a read POST always does),
so each list takes ``topic`` through a subclass with that one field more;
every other unknown field is still refused. The list action's own body calls
``observe_filter.apply_topic_filter``, which turns the topic into the id-list
filter, and ``observe_filter.attach_topic_meta``, which puts
``metadata.topic_filter`` in the response. ``@action`` stays directly on the
handler, as the list deadline wrappers expect."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest
from django.http import QueryDict
from django.utils import timezone
from rest_framework.response import Response

from tfc.utils.api_contracts import _validate_serializer
from tracer.serializers.topics_assignments import (
    TraceListTopicQuerySerializer,
    TraceObserveListTopicQuerySerializer,
    TraceSessionListTopicQuerySerializer,
)
from tracer.serializers.trace import TraceObserveListQuerySerializer
from tracer.serializers.trace_session import TraceSessionListQuerySerializer
from tracer.services.topics import observe_filter, store
from tracer.tests import _topics

TOPIC = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e"
PROJECT = str(uuid.uuid4())


def _query(**values):
    query = QueryDict(mutable=True)
    for key, value in values.items():
        query[key] = value
    return query


# ─── The serializers ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "serializer, extra",
    [
        (TraceSessionListTopicQuerySerializer, {"project_id": PROJECT}),
        (TraceObserveListTopicQuerySerializer, {"project_id": PROJECT}),
        (TraceListTopicQuerySerializer, {"project_version_id": PROJECT}),
    ],
)
@pytest.mark.parametrize("read_post", [False, True])
def test_each_list_takes_a_topic_and_still_refuses_other_fields(
    serializer, extra, read_post
):
    _, errors, valid = _validate_serializer(
        serializer,
        _query(topic=f"want:{TOPIC}", filters="[]", **extra),
        reject_unknown_fields=read_post,
    )
    assert valid, errors
    _, errors, valid = _validate_serializer(
        serializer,
        _query(topic=f"want:{TOPIC}", nope="1", **extra),
        reject_unknown_fields=read_post,
    )
    assert not valid
    assert "nope" in errors


@pytest.mark.parametrize(
    "base, extra",
    [
        (TraceSessionListQuerySerializer, {"project_id": PROJECT}),
        (TraceObserveListQuerySerializer, {"project_id": PROJECT}),
    ],
)
def test_the_base_serializers_refuse_a_topic(base, extra):
    _, errors, valid = _validate_serializer(
        base, _query(topic=f"want:{TOPIC}", **extra)
    )
    assert not valid
    assert "topic" in errors


# ─── The list actions are wired ──────────────────────────────────────────────
def _wired(view_method, serializer):
    schema = getattr(view_method, "_swagger_auto_schema", {})
    assert schema["get"]["query_serializer"] is serializer
    assert schema["post"]["request_body"] is serializer
    # The deadline wrapper's one-hop ``__wrapped__`` is the action's handler.
    handler = unwrap(view_method)
    assert handler is view_method.__wrapped__
    for name in ("apply_topic_filter", "attach_topic_meta"):
        assert name in handler.__code__.co_names, name
        assert handler.__globals__[name] is getattr(observe_filter, name)


def test_the_three_lists_use_the_topic_serializers_and_filter():
    from tracer.views.trace import TraceView
    from tracer.views.trace_session import TraceSessionView

    _wired(TraceSessionView.list_sessions, TraceSessionListTopicQuerySerializer)
    _wired(TraceView.list_traces_of_session, TraceObserveListTopicQuerySerializer)
    _wired(TraceView.list_traces, TraceListTopicQuerySerializer)
    # The Trace lists hold the topic's newest TRACE_LIST_MAX_IDS units, which
    # their bounded read pages through; Sessions keeps the full cap.
    for method in (TraceView.list_traces_of_session, TraceView.list_traces):
        handler = unwrap(method)
        assert "TRACE_LIST_MAX_IDS" in handler.__code__.co_names
        assert (
            handler.__globals__["TRACE_LIST_MAX_IDS"]
            is observe_filter.TRACE_LIST_MAX_IDS
        )
    sessions = unwrap(TraceSessionView.list_sessions)
    assert "TRACE_LIST_MAX_IDS" not in sessions.__code__.co_names


# ─── The session list, end to end (ClickHouse stubbed) ──────────────────────
@contextmanager
def _session_list(observe_project, *, topics_on=True):
    from tracer.views import trace_session as view_module

    captured = {}

    def list_clickhouse(
        request, project_id, project, analytics, validated_data, **kwargs
    ):
        captured["filters"] = list(validated_data.get("filters") or [])
        captured["data"] = dict(validated_data)
        return Response(
            {
                "status": True,
                "result": {"metadata": {"total_rows": 0}, "table": [], "config": []},
            }
        )

    @contextmanager
    def no_pg_bound(_deadline):
        yield

    projects = mock.MagicMock()
    projects.get.return_value = SimpleNamespace(
        id=str(observe_project.id), source="observe"
    )
    view = view_module.TraceSessionView.__new__(view_module.TraceSessionView)
    with (
        mock.patch.object(
            view_module.ReadDeadline, "start", return_value=mock.MagicMock()
        ),
        mock.patch.object(
            view_module, "_bounded_session_list_postgres_reads", no_pg_bound
        ),
        mock.patch.object(
            view_module, "_project_queryset_for_request", return_value=projects
        ),
        mock.patch.object(
            view_module, "V2AnalyticsQueryService", return_value=mock.MagicMock()
        ),
        mock.patch.object(
            view, "_build_bookmark_filter", return_value=None, create=True
        ),
        mock.patch.object(
            view, "_list_sessions_clickhouse", side_effect=list_clickhouse, create=True
        ),
        mock.patch(
            "tracer.services.topics.gate.topics_enabled", return_value=topics_on
        ),
        mock.patch(
            "tracer.views.topics._common.scoped_project", return_value=observe_project
        ),
    ):
        yield view, captured


def _request(observe_project, *, post, **values):
    organization = SimpleNamespace(id=observe_project.organization_id)
    base = {
        "organization": organization,
        "user": SimpleNamespace(organization=organization, is_authenticated=True),
    }
    if post:
        return SimpleNamespace(
            method="POST", query_params=QueryDict(""), data=values, **base
        )
    return SimpleNamespace(method="GET", query_params=_query(**values), data={}, **base)


def _sorted(observe_project, count):
    refunds = _topics.topic(observe_project, "Refunds")
    for index in range(count):
        reading = store.upsert_fact(
            observe_project,
            "sessions",
            f"s{index}",
            started_at=timezone.now() - timedelta(hours=index + 1),
        )
        store.assign(
            observe_project,
            "want",
            reading,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    return refunds


@pytest.mark.django_db
@pytest.mark.parametrize("post", [False, True])
def test_the_session_list_filters_to_the_topic_and_says_so(observe_project, post):
    from tracer.views.trace_session import TraceSessionView

    refunds = _sorted(observe_project, 2)
    request = _request(
        observe_project,
        post=post,
        project_id=str(observe_project.id),
        filters="[]",
        topic=f"want:{refunds.id}",
    )
    with _session_list(observe_project) as (view, captured):
        view.request = request
        response = TraceSessionView.list_sessions(view, request)
    assert response.status_code == 200, getattr(response, "data", None)
    assert "topic" not in captured["data"]
    id_filter = captured["filters"][-1]
    assert id_filter["column_id"] == "session_id"
    assert id_filter["filter_config"]["filter_op"] == "in"
    assert id_filter["filter_config"]["filter_value"] == ["s0", "s1"]
    meta = response.data["result"]["metadata"]["topic_filter"]
    assert meta["name"] == "Refunds" and meta["matched"] == 2


# ─── The chart over the session list ─────────────────────────────────────────
@pytest.fixture
def session_chart(auth_client, observe_project):
    """Posts the chart's request; returns the filters it was read with."""

    def post(topics_on=True, **body):
        graph = {
            "metric_name": "session_count",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
        with (
            mock.patch(
                "tracer.views.trace_session.fetch_session_graph_ch", return_value=graph
            ) as read,
            mock.patch(
                "tracer.services.topics.gate.topics_enabled", return_value=topics_on
            ),
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "req_data_config": {"id": "session_count", "type": "SYSTEM_METRIC"},
                    "filters": [],
                    **body,
                },
                format="json",
            )
        assert response.status_code == 200, response.data
        return read.call_args.kwargs["filters"]

    return post


@pytest.mark.django_db
def test_the_session_chart_is_narrowed_to_the_topic_of_its_list(
    observe_project, session_chart
):
    refunds = _sorted(observe_project, 70)
    param = f"want:{refunds.id};outcome=unresolved"

    window, narrowed = session_chart(topic=param)

    # The topic itself, whatever its size: the reader puts its units there.
    assert window["column_id"] == "created_at"
    assert narrowed["filter_config"]["filter_value"] == param
    units = observe_filter.with_topic_units(
        str(observe_project.id), session_chart(topic=f"want:{refunds.id}")
    )
    assert units[-1]["column_id"] == "session_id"
    assert units[-1]["filter_config"]["filter_value"] == [f"s{n}" for n in range(70)]


@pytest.mark.django_db
def test_a_session_chart_filter_never_names_a_topic(auth_client, observe_project):
    """Only ``topic`` does, which asks whether the caller has Topics."""
    refunds = _sorted(observe_project, 1)
    response = auth_client.post(
        "/tracer/trace-session/get_session_graph_data/",
        {
            "project_id": str(observe_project.id),
            "interval": "day",
            "req_data_config": {"id": "session_count", "type": "SYSTEM_METRIC"},
            "filters": [
                {
                    "column_id": "insights_topic",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": f"want:{refunds.id}",
                    },
                }
            ],
        },
        format="json",
    )
    assert response.status_code == 400, response.data


@pytest.mark.django_db
def test_the_session_chart_shows_every_session_where_its_list_does(
    observe_project, session_chart
):
    refunds = _sorted(observe_project, 1)
    assert len(session_chart()) == 1
    assert len(session_chart(topic="")) == 1
    assert len(session_chart(topic=f"want:{TOPIC}")) == 1
    assert len(session_chart(topics_on=False, topic=f"want:{refunds.id}")) == 1


# ─── The charts over the trace and voice call lists ─────────────────────────
@pytest.fixture
def trace_chart(auth_client, observe_project):
    """Posts the request of what stands over the Trace tab's list; returns the
    response and the topics it was read for."""

    def post(over, topics_on=True, **body):
        empty = {
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
        body = {"project_id": str(observe_project.id), "filters": [], **body}
        if over == "agent graph":
            path, read = "trace/agent_graph", "trace.fetch_agent_graph_ch"
            graph = {"nodes": [], "edges": [], "path_edges": [], **empty}
        else:
            path, read = "trace/get_graph_methods", "trace.fetch_system_metric_graph_ch"
            graph = {"metric_name": "latency", "data": [], **empty}
            body = {
                "interval": "day",
                "observe_type": over,
                "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
                **body,
            }
            if over == "sessions":
                path = "trace-session/get_session_graph_data"
                read = "trace_session.fetch_session_graph_ch"
                del body["observe_type"]
        with (
            mock.patch(f"tracer.views.{read}", return_value=graph) as read,
            mock.patch(
                "tracer.services.topics.gate.topics_enabled", return_value=topics_on
            ),
        ):
            response = auth_client.post(f"/tracer/{path}/", body, format="json")
        if not read.called:
            return response, None
        return response, [
            item["filter_config"]["filter_value"]
            for item in read.call_args.kwargs["filters"]
            if item["column_id"] == "insights_topic"
        ]

    return post


OVER_THE_TRACE_LIST = pytest.mark.parametrize("over", ["trace", "voice", "agent graph"])


@pytest.mark.django_db
@OVER_THE_TRACE_LIST
def test_the_trace_charts_are_narrowed_to_the_topic_of_their_list(
    observe_project, trace_chart, over
):
    refunds = _sorted(observe_project, 1)
    param = f"want:{refunds.id};outcome=unresolved"

    response, topics = trace_chart(over, topic=param)

    assert response.status_code == 200, response.data
    assert topics == [param]


@pytest.mark.django_db
@OVER_THE_TRACE_LIST
def test_a_trace_chart_filter_never_names_a_topic(observe_project, trace_chart, over):
    refunds = _sorted(observe_project, 1)
    named = {
        "column_id": "insights_topic",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": f"want:{refunds.id}",
        },
    }

    response, topics = trace_chart(over, filters=[named])

    assert response.status_code == 400, response.data
    assert topics is None


@pytest.mark.django_db
@OVER_THE_TRACE_LIST
def test_the_trace_charts_show_every_trace_where_their_list_does(
    observe_project, trace_chart, over
):
    refunds = _sorted(observe_project, 1)
    for asked in (
        {},
        {"topic": ""},
        {"topic": f"want:{TOPIC}"},
        {"topics_on": False, "topic": f"want:{refunds.id}"},
    ):
        response, topics = trace_chart(over, **asked)
        assert response.status_code == 200, response.data
        assert topics == [], asked


@pytest.mark.django_db
@pytest.mark.parametrize("over", ["sessions", "trace", "voice", "agent graph"])
def test_a_topic_with_more_than_a_chart_shows_is_refused_in_so_many_words(
    observe_project, trace_chart, monkeypatch, over
):
    """At once, and for good: said to be on its way, or to be asked for again,
    it was, and each time a job was started that could only fail."""
    refunds, facts, now = _bulk_sorted(observe_project, 3)
    monkeypatch.setattr(observe_filter, "CHART_MAX_IDS", 2)

    refused, topics = trace_chart(over, topic=f"want:{refunds.id}")

    assert refused.status_code == 400, refused.data
    assert refused.data["code"] == "topic_too_large"
    assert refused.data["message"] == (
        "This topic has more than 2 sessions in this time range, more than a"
        " chart can show. Choose a shorter one."
    )
    assert topics is None
    # A time range, or a slice of the topic, that holds as many as fit does.
    since = [facts[1].started_at.isoformat(), (now + timedelta(days=1)).isoformat()]
    fits = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": since,
        },
    }
    for asked in (
        {"topic": f"want:{refunds.id}", "filters": [fits]},
        {"topic": f"want:{refunds.id};outcome=resolved"},
    ):
        drawn, topics = trace_chart(over, **asked)
        assert drawn.status_code == 200, drawn.data
        assert topics == [asked["topic"]]


@pytest.mark.django_db
def test_an_unknown_read_post_field_is_still_refused(observe_project):
    from tracer.views.trace_session import TraceSessionView

    request = _request(
        observe_project,
        post=True,
        project_id=str(observe_project.id),
        topic=f"want:{TOPIC}",
        nope="1",
    )
    with _session_list(observe_project) as (view, captured):
        view.request = request
        response = TraceSessionView.list_sessions(view, request)
    assert response.status_code == 400
    assert captured == {}


def _bulk_sorted(observe_project, count):
    """A topic of ``count`` sessions, one a second back from now, newest
    first in the returned facts."""
    from tracer.models.topics import TopicAssignment, TopicSessionFact

    refunds = _topics.topic(observe_project, "Refunds")
    now = timezone.now()
    facts = [
        TopicSessionFact(
            project=observe_project,
            unit="sessions",
            unit_id=str(uuid.uuid4()),
            started_at=now - timedelta(seconds=index + 1),
        )
        for index in range(count)
    ]
    TopicSessionFact.no_workspace_objects.bulk_create(facts, batch_size=2000)
    TopicAssignment.no_workspace_objects.bulk_create(
        [
            TopicAssignment(
                project=observe_project,
                lens="want",
                fact=fact,
                unit_id=fact.unit_id,
                started_at=fact.started_at,
                topic=refunds,
                assigned_by="centroid",
                taxonomy_version=1,
            )
            for fact in facts
        ],
        batch_size=2000,
    )
    return refunds, facts, now


@pytest.mark.django_db
def test_a_13k_topic_filters_to_its_newest_10000_and_counts_all(observe_project):
    refunds, facts, now = _bulk_sorted(observe_project, 13_000)

    entries, meta = observe_filter.topic_filter_entries(
        str(observe_project.id),
        f"want:{refunds.id}",
        "sessions",
        (now - timedelta(days=1), now),
    )

    (id_filter,) = entries
    assert id_filter["column_id"] == "session_id"
    assert id_filter["filter_config"]["filter_value"] == [
        fact.unit_id for fact in facts[: observe_filter.MAX_IDS]
    ]
    topic_filter = meta["topic_filter"]
    assert topic_filter["matched"] == 13_000
    assert topic_filter["truncated"] is True


@pytest.mark.django_db
def test_the_session_list_statements_send_a_10k_topic_as_external_data():
    """Every statement the session list issues for a topic of 10,000
    sessions keeps the ids out of its SQL text: the client sends them as
    an external table, so the statement stays far under max_query_size."""
    from tracer.services.clickhouse.external_id_sets import externalize_id_sets
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    ids = [str(uuid.uuid4()) for _ in range(observe_filter.MAX_IDS)]
    end = timezone.now()
    builder = SessionListQueryBuilderV2(
        project_id=PROJECT,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        (end - timedelta(days=7)).isoformat(),
                        end.isoformat(),
                    ],
                },
            },
            {
                "column_id": "session_id",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": ids,
                },
            },
        ],
        page_size=25,
    )
    statements = [
        builder.build_candidate_page_query(),
        builder.build_candidate_count_query(),
    ]
    for sql, params in statements:
        assert any(
            isinstance(value, tuple) and len(value) == len(ids)
            for value in params.values()
        )
        sent, bound, tables = externalize_id_sets(sql, params)
        assert tables, sql[:400]
        assert all(len(table["data"]) == len(ids) for table in tables)
        inlined = [
            name
            for name, value in bound.items()
            if isinstance(value, tuple | list) and len(value) > 100
        ]
        assert inlined == [], [
            sql[max(0, sql.find(f"%({name})s") - 200) :][:400] for name in inlined
        ]
        assert ids[0] not in sent and ids[-1] not in sent
        assert len(sent) < 200_000


@pytest.mark.django_db
@pytest.mark.parametrize("column", ["session_id", "trace_id"])
def test_the_trace_list_statement_sends_a_10k_topic_as_external_data(column):
    """The Trace list narrowed to a topic: by session (a sessions project)
    or by trace (a project read by traces or calls)."""
    from tracer.services.clickhouse.external_id_sets import externalize_id_sets
    from tracer.services.clickhouse.v2.query_builders.observe_usage import (
        ObserveTraceListQueryBuilderV2,
    )

    ids = [str(uuid.uuid4()) for _ in range(observe_filter.MAX_IDS)]
    end = timezone.now()
    builder = ObserveTraceListQueryBuilderV2(
        project_id=PROJECT,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        (end - timedelta(days=7)).isoformat(),
                        end.isoformat(),
                    ],
                },
            },
            {
                "column_id": column,
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": ids,
                },
            },
        ],
        page_size=25,
    )
    sql, params = builder.build()
    sent, bound, tables = externalize_id_sets(sql, params)
    assert tables, sql[:400]
    inlined = [
        name
        for name, value in bound.items()
        if isinstance(value, tuple | list) and len(value) > 100
    ]
    assert inlined == [], [
        sql[max(0, sql.find(f"%({name})s") - 200) :][:400] for name in inlined
    ]
    assert ids[0] not in sent and ids[-1] not in sent


class _Recorder:
    """A ClickHouse stand-in that answers every statement with no rows and
    keeps each one, as the client would send it after external data."""

    def __init__(self):
        from types import SimpleNamespace

        from clickhouse_driver import Client

        self.driver = Client(host="localhost")
        # Never connected, so tell the renderer the server's zone for dates.
        self.driver.connection.context.server_info = SimpleNamespace(
            get_timezone=lambda: "UTC"
        )
        self.sizes: list[int] = []
        self.external = 0

    def execute_ch_query(self, query, params=None, timeout_ms=None, settings=None, **_):
        from tracer.services.clickhouse.external_id_sets import externalize_id_sets
        from tracer.services.clickhouse.query_service import QueryResult

        sent, bound, tables = externalize_id_sets(query, dict(params or {}))
        rendered = self.driver.substitute_params(
            sent, bound or {}, self.driver.connection.context
        )
        self.sizes.append(len(rendered))
        self.external += len(tables)
        return QueryResult(
            data=[], row_count=0, backend_used="clickhouse", query_time_ms=1.0
        )


@pytest.mark.django_db
@pytest.mark.parametrize("column", ["session_id", "trace_id"])
def test_the_trace_list_reader_sends_a_10k_topic_as_external_data(column):
    """The Trace list's bounded filter page (where QA saw the 500): every
    statement it issues for a 10,000-id topic stays under max_query_size."""
    from tracer.selectors.trace_filter_reads import read_bounded_filter_page
    from tracer.services.clickhouse.v2.query_builders.observe_usage import (
        ObserveTraceListQueryBuilderV2,
    )

    ids = [str(uuid.uuid4()) for _ in range(observe_filter.MAX_IDS)]
    end = timezone.now()
    filters = [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [
                    (end - timedelta(days=7)).isoformat(),
                    end.isoformat(),
                ],
            },
        },
        {
            "column_id": column,
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ids,
            },
        },
    ]
    builder = ObserveTraceListQueryBuilderV2(
        project_id=PROJECT, filters=filters, page_size=25
    )
    recorder = _Recorder()

    read_bounded_filter_page(
        builder=builder,
        analytics=recorder,
        filters=filters,
        key_field="trace_id",
        page_number=0,
        page_size=25,
        deadline_ms=60_000,
    )

    assert recorder.sizes
    assert recorder.external > 0
    assert max(recorder.sizes) < 262_144, recorder.sizes


@pytest.mark.django_db
def test_with_topics_off_the_session_list_reads_as_before(observe_project):
    from tracer.views.trace_session import TraceSessionView

    refunds = _sorted(observe_project, 1)
    request = _request(
        observe_project,
        post=False,
        project_id=str(observe_project.id),
        filters="[]",
        topic=f"want:{refunds.id}",
    )
    with _session_list(observe_project, topics_on=False) as (view, captured):
        view.request = request
        response = TraceSessionView.list_sessions(view, request)
    assert response.status_code == 200
    assert captured["filters"] == []
    assert "topic_filter" not in response.data["result"]["metadata"]
