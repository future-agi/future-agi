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
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _CLICKHOUSE_MAX_QUERY_SIZE_BYTES,
)
from tracer.services.topics import observe_filter, store
from tracer.tests import _topics
from tracer.tests.test_bounded_trace_filter_reads import _render_driver_sql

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


# ─── A full topic fits the statements the lists send ────────────────────────
def _full_topic(column):
    """A week of a list, narrowed to the most ids a topic gives it."""
    end = timezone.now()
    ids = [str(uuid.uuid4()) for _ in range(observe_filter.MAX_IDS)]
    return [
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


def _sent_bytes(sql, params):
    """The statement's size once the driver has written its values into it."""
    return len(_render_driver_sql(sql, params).encode())


# Each id is 36 characters in quotes, so a statement holding them all is longer.
FULL_TOPIC_BYTES = observe_filter.MAX_IDS * 38


def test_a_full_topic_fits_the_session_list_s_statements():
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    builder = SessionListQueryBuilderV2(
        project_id=PROJECT, filters=_full_topic("session_id"), page_size=25
    )
    for statement in (
        builder.build_candidate_page_query(),
        builder.build_candidate_count_query(),
    ):
        size = _sent_bytes(*statement)
        assert FULL_TOPIC_BYTES < size < _CLICKHOUSE_MAX_QUERY_SIZE_BYTES


@pytest.mark.django_db
@pytest.mark.parametrize("column", ["session_id", "trace_id"])
def test_a_full_topic_fits_the_trace_list_s_statements(column):
    """By session in a sessions project, by trace in one read by traces."""
    from tracer.selectors.trace_filter_reads import (
        _MAX_CANDIDATES,
        read_bounded_filter_page,
    )
    from tracer.services.clickhouse.query_service import QueryResult
    from tracer.services.clickhouse.v2.query_builders.observe_usage import (
        ObserveTraceListQueryBuilderV2,
    )

    sizes: list[int] = []

    class Recorder:
        """Answers every statement with no rows, and keeps its size."""

        def execute_ch_query(self, query, params=None, **_options):
            sizes.append(_sent_bytes(query, params or {}))
            return QueryResult(
                data=[], row_count=0, backend_used="clickhouse", query_time_ms=1.0
            )

    filters = _full_topic(column)
    builder = ObserveTraceListQueryBuilderV2(
        project_id=PROJECT, filters=filters, page_size=25
    )
    read_bounded_filter_page(
        builder=builder,
        analytics=Recorder(),
        filters=filters,
        key_field="trace_id",
        page_number=0,
        page_size=25,
        deadline_ms=60_000,
    )
    assert FULL_TOPIC_BYTES < max(sizes) < _CLICKHOUSE_MAX_QUERY_SIZE_BYTES
    # No candidate was found, so none was checked. The statement that checks
    # them holds the largest batch of them as well as the topic's ids.
    candidates = [str(uuid.uuid4()) for _ in range(_MAX_CANDIDATES)]
    size = _sent_bytes(*builder.build_filter_match_query(candidates))
    assert FULL_TOPIC_BYTES < size < _CLICKHOUSE_MAX_QUERY_SIZE_BYTES
