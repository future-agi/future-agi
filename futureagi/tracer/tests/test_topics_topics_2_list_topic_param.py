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
