"""A voice project's call list narrowed to a topic, as the trace list is.

"Open all N in Trace" on a voice topic opens the Trace tab, which lists the
project's calls (list_voice_calls). The list takes ``topic`` through its
own serializer subclass, turns it into the id-list filter on ``trace_id``
(a voice project's topics count calls, which are traces) and names the
topic back in ``metadata.topic_filter`` beside the page. Without a topic
the list reads as before.
"""

from __future__ import annotations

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
from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.serializers.topics_assignments import (
    TraceVoiceCallListTopicQuerySerializer,
)
from tracer.services.topics import observe_filter, store
from tracer.tests import _topics

TOPIC = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e"
PROJECT = "5d0f9a52-3c41-4d0e-8a7b-2f6e1c9b0a13"


def _query(**values):
    query = QueryDict(mutable=True)
    for key, value in values.items():
        query[key] = value
    return query


@pytest.mark.parametrize("read_post", [False, True])
def test_the_call_list_takes_a_topic(read_post):
    _, errors, valid = _validate_serializer(
        TraceVoiceCallListTopicQuerySerializer,
        _query(topic=f"want:{TOPIC}", filters="[]", project_id=PROJECT),
        reject_unknown_fields=read_post,
    )
    assert valid, errors


def test_the_call_list_still_refuses_other_fields():
    _, errors, valid = _validate_serializer(
        TraceVoiceCallListTopicQuerySerializer,
        _query(topic=f"want:{TOPIC}", nope="1", project_id=PROJECT),
        reject_unknown_fields=True,
    )
    assert not valid
    assert "nope" in errors


def test_the_call_list_uses_the_topic_serializer_and_filter():
    from tracer.views.trace import TraceView

    method = TraceView.list_voice_calls
    schema = getattr(method, "_swagger_auto_schema", {})
    assert schema["get"]["query_serializer"] is TraceVoiceCallListTopicQuerySerializer
    assert schema["post"]["request_body"] is TraceVoiceCallListTopicQuerySerializer
    handler = unwrap(method)
    for name in ("apply_topic_filter", "attach_topic_meta"):
        assert name in handler.__code__.co_names, name
        assert handler.__globals__[name] is getattr(observe_filter, name)


def _calls(project, count):
    """A voice project's topic of ``count`` calls, an hour apart."""
    TopicConfig.objects.create(
        project=project, enabled=True, status=TopicConfigStatus.LIVE, unit="traces"
    )
    reschedule = _topics.topic(project, "Reschedule")
    for index in range(count):
        reading = store.upsert_fact(
            project,
            "traces",
            f"call-{index}",
            started_at=timezone.now() - timedelta(hours=index + 1),
        )
        store.assign(
            project,
            "want",
            reading,
            str(reschedule.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    return reschedule


@contextmanager
def _call_list(project):
    from tracer.views import trace as trace_view

    captured = {}

    def list_clickhouse(view, request, project_id, validated_data, *args, **kwargs):
        captured["filters"] = list(validated_data.get("filters") or [])
        captured["data"] = dict(validated_data)
        return Response(
            {"count": 0, "count_is_lower_bound": False, "results": [], "config": []}
        )

    projects = SimpleNamespace(
        filter=lambda **_kwargs: SimpleNamespace(first=lambda: project)
    )
    with (
        mock.patch.object(
            trace_view, "request_project_queryset", lambda _r, **_k: projects
        ),
        mock.patch.object(trace_view, "V2AnalyticsQueryService", mock.MagicMock),
        mock.patch.object(
            trace_view.TraceView, "_list_voice_calls_clickhouse", list_clickhouse
        ),
        mock.patch("tracer.services.topics.gate.topics_enabled", return_value=True),
        mock.patch("tracer.views.topics._common.scoped_project", return_value=project),
    ):
        yield trace_view, captured


def _listed(trace_view, project, **query):
    organization = SimpleNamespace(id=project.organization_id)
    request = SimpleNamespace(
        method="POST",
        query_params=QueryDict(""),
        data={},
        organization=organization,
        user=SimpleNamespace(organization=organization, is_authenticated=True),
        validated_query_data={
            "project_id": project.id,
            "filters": [],
            "page": 1,
            "page_size": 30,
            **query,
        },
    )
    view = trace_view.TraceView()
    view.request = request
    return unwrap(trace_view.TraceView.list_voice_calls)(view, request)


@pytest.mark.django_db
def test_the_call_list_filters_to_the_topics_calls_and_says_so(observe_project):
    reschedule = _calls(observe_project, 2)

    with _call_list(observe_project) as (trace_view, captured):
        response = _listed(trace_view, observe_project, topic=f"want:{reschedule.id}")

    assert response.status_code == 200, getattr(response, "data", None)
    assert "topic" not in captured["data"]
    id_filter = captured["filters"][-1]
    assert id_filter["column_id"] == "trace_id"
    assert id_filter["filter_config"]["filter_op"] == "in"
    assert id_filter["filter_config"]["filter_value"] == ["call-0", "call-1"]
    meta = response.data["metadata"]["topic_filter"]
    assert meta["name"] == "Reschedule"
    assert meta["matched"] == 2


def _topic_entry(ids):
    """The id-list filter ``topic_filter_entries`` gives a calls topic."""
    return {
        "column_id": "trace_id",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": list(ids),
        },
    }


def _voice_builder(ids):
    from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
        VoiceCallListQueryBuilderV2,
    )

    end = timezone.now()
    return VoiceCallListQueryBuilderV2(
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
            _topic_entry(ids),
        ],
        page_size=25,
    )


def test_the_call_list_query_reads_the_topics_calls():
    """The voice call list's own query (its classifier over a candidate
    batch, through the trace selector it delegates to) takes the topic's
    id-list filter and binds its ids."""
    builder = _voice_builder(["topic-call-a", "topic-call-b"])
    sql, params = builder.build_filter_match_query(["trace-a"])

    bound = repr(sorted(params.items(), key=lambda item: item[0]))
    assert "topic-call-a" in sql + bound
    assert "topic-call-b" in sql + bound


def test_the_call_list_query_sends_a_10k_topic_as_external_data():
    """A topic of 10,000 calls keeps its ids out of the statement's text, as
    on the trace list, so the statement stays under max_query_size."""
    from tracer.services.clickhouse.external_id_sets import externalize_id_sets

    ids = [f"call-{index:05d}" for index in range(observe_filter.MAX_IDS)]
    sql, params = _voice_builder(ids).build_filter_match_query(["trace-a"])

    sent, _bound, tables = externalize_id_sets(sql, params)
    assert tables, sql[:400]
    assert ids[0] not in sent and ids[-1] not in sent


@pytest.mark.django_db
def test_without_a_topic_the_call_list_reads_as_before(observe_project):
    _calls(observe_project, 2)

    with _call_list(observe_project) as (trace_view, captured):
        response = _listed(trace_view, observe_project)

    assert response.status_code == 200
    assert captured["filters"] == []
    assert "metadata" not in response.data
