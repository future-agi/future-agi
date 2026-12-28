"""Each listed unit's topic: POST /tracer/topics/assignments/lookup/ (E36).

It needs the Topics entitlement, answers 404 while Topics is off or the
project is not the caller's, 409 while Topics is not live, and is open to
Viewers. Ids are answered as asked, in any spelling of the same uuid; a
unit in Other reads "Other"; a lens list narrows the answer."""

from __future__ import annotations

import uuid
from datetime import timedelta
from importlib import import_module

import pytest
from django.conf import settings as django_settings
from django.urls import path
from django.utils import timezone
from rest_framework import status

from tracer.models.project import Project
from tracer.models.topics import TopicConfigStatus
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.services.topics import store
from tracer.tests import _topics
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.assignments import TopicAssignmentsLookupView

LOOKUP = "/tracer/topics/assignments/lookup/"
TRACES = "/tracer/trace/list_traces_of_session/"

urlpatterns = [
    path(LOOKUP.lstrip("/"), TopicAssignmentsLookupView.as_view()),
    *import_module(django_settings.ROOT_URLCONF).urlpatterns,
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings):
    enterprise("topics", "insights")
    settings.CLOUD_DEPLOYMENT = ""
    settings.TOPICS_TAB = True
    return settings


def post(client, project, unit_ids, **body):
    return client.post(
        LOOKUP,
        {"project_id": str(project.id), "unit_ids": unit_ids, **body},
        format="json",
    )


def _read(project, unit_id, topic, lens="want"):
    reading = store.upsert_fact(
        project, "sessions", unit_id, started_at=timezone.now() - timedelta(hours=1)
    )
    store.assign(
        project,
        lens,
        reading,
        str(topic.id) if topic else None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    return reading


def test_each_unit_gets_its_topics_as_asked(auth_client, observe_project):
    _topics.live(observe_project)
    refunds = _topics.topic(observe_project, "Refunds")
    failing = _topics.topic(observe_project, "Tool failed", lens="short")
    session = uuid.uuid4()
    _read(observe_project, str(session), refunds)
    _read(observe_project, str(session), failing, lens="short")
    _read(observe_project, "s-other", None)
    asked = session.hex.upper()

    response = post(auth_client, observe_project, [asked, "s-other", "s-unread"])

    assert response.status_code == status.HTTP_200_OK, response.content
    topics = response.json()["result"]["topics"]
    assert set(topics) == {asked, "s-other", "s-unread"}
    assert {entry["lens"]: entry["name"] for entry in topics[asked]} == {
        "want": "Refunds",
        "short": "Tool failed",
    }
    assert topics["s-other"] == [
        {
            "lens": "want",
            "topic_id": None,
            "name": "Other",
            "status": "other",
            "sorting": False,
        }
    ]
    assert topics["s-unread"] == []


def _turn(project, session, started, attributes):
    """One trace's root span as ClickHouse stores it."""
    return {
        "id": uuid.uuid4().hex[:16],
        "trace_id": str(uuid.uuid4()),
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
        "parent_span_id": None,
        "name": "turn",
        "observation_type": "chain",
        "status": "OK",
        "start_time": started,
        "end_time": started + timedelta(seconds=1),
        "latency_ms": 1000,
        "cost": 0.01,
        "span_attributes": attributes,
        "trace_session_id": session,
        "created_at": started,
        "updated_at": started,
    }


@pytest.mark.integration
@pytest.mark.parametrize(
    "paging",
    [
        {"cursor_mode": True},  # as the page asks
        {"page_number": 0},
        {"sort_params": [{"column_id": "cost", "direction": "desc"}]},
    ],
    ids=["cursor", "numbered", "by cost"],
)
def test_a_trace_row_carries_the_id_its_sessions_topic_is_read_by(
    auth_client, observe_project, organization, workspace, paging
):
    """Observe's Trace list, then the lookup by its rows' session ids, as the
    Topic column asks. Topics keeps a session under its id; the customer's
    name for it may read like an id, be longer than the lookup takes, or not
    be on the root span at all."""
    _topics.live(observe_project)
    here = observe_project.id
    chat = deterministic_trace_session_id(here, "wc-90351b85c597")
    uuid_name = str(uuid.uuid4())
    long_name = "conversation-" * 60
    earlier, seeded = str(uuid.uuid4()), str(uuid.uuid4())
    sessions = {
        "by name": (chat, {"session.id": "wc-90351b85c597"}),
        "own attributes": (
            deterministic_trace_session_id(here, "crm"),
            {"session.id": "crm", "session_id": "crm-1", "trace_session_id": "mine"},
        ),
        "a uuid for a name": (
            deterministic_trace_session_id(here, uuid_name),
            {"session.id": uuid_name},
        ),
        "a long name": (
            deterministic_trace_session_id(here, long_name),
            {"session.id": long_name},
        ),
        "no name on the root": (deterministic_trace_session_id(here, "imported"), {}),
        # An id from before ids were derived from the name, and a session
        # whose id is its name.
        "an earlier id": (earlier, {"session.id": "from the spring"}),
        "the id itself": (seeded, {"session.id": seeded}),
    }
    hour = timezone.now().replace(minute=0, second=0, microsecond=0)
    spans, expected = [], {}
    for index, (name, (session, attributes)) in enumerate(sessions.items()):
        started = hour - timedelta(hours=2, minutes=index)
        span = _turn(observe_project, str(session), started, attributes)
        spans.append(span)
        expected[span["trace_id"]] = (str(session), name)
        _read(observe_project, str(session), _topics.topic(observe_project, name))
    alone = _turn(observe_project, None, hour - timedelta(hours=3), {})
    seed_ch_spans([*spans, alone])
    # The same name in another project is another session.
    elsewhere = Project.objects.create(
        name="Second",
        organization=organization,
        workspace=workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    theirs = str(deterministic_trace_session_id(elsewhere.id, "wc-90351b85c597"))
    _read(elsewhere, theirs, _topics.topic(elsewhere, "Not this project's"))

    response = auth_client.post(
        TRACES,
        {
            "project_id": str(here),
            "page_size": 25,
            **paging,
            "filters": [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            (hour - timedelta(days=1)).isoformat(),
                            hour.isoformat(),
                        ],
                    },
                }
            ],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["trace_id"]: row for row in response.json()["result"]["table"]}
    assert set(rows) == {*expected, alone["trace_id"]}
    assert rows.pop(alone["trace_id"])["trace_session_id"] is None
    ids = {trace: row["trace_session_id"] for trace, row in rows.items()}
    assert ids == {trace: session for trace, (session, _) in expected.items()}
    # The customer's name for the session stays in its own cell.
    assert rows[spans[0]["trace_id"]]["session.id"] == "wc-90351b85c597"

    response = post(auth_client, observe_project, [*ids.values(), theirs])
    assert response.status_code == status.HTTP_200_OK, response.content
    topics = response.json()["result"]["topics"]
    assert topics.pop(theirs) == []
    assert {session: entries[0]["name"] for session, entries in topics.items()} == dict(
        expected.values()
    )


def test_a_lens_list_narrows_the_answer(auth_client, observe_project):
    _topics.live(observe_project)
    refunds = _topics.topic(observe_project, "Refunds")
    failing = _topics.topic(observe_project, "Tool failed", lens="short")
    _read(observe_project, "s1", refunds)
    _read(observe_project, "s1", failing, lens="short")
    response = post(auth_client, observe_project, ["s1"], lenses=["short"])
    assert [entry["lens"] for entry in response.json()["result"]["topics"]["s1"]] == [
        "short"
    ]


def test_a_topic_still_sorting_says_so(auth_client, observe_project):
    _topics.live(observe_project)
    added = _topics.topic(
        observe_project,
        "New",
        sort_progress={"started_at": timezone.now().isoformat(), "finished_at": None},
    )
    _read(observe_project, "s1", added)
    entry = post(auth_client, observe_project, ["s1"]).json()["result"]["topics"]["s1"][
        0
    ]
    assert entry["sorting"] is True


def test_at_most_500_ids(auth_client, observe_project):
    _topics.live(observe_project)
    response = post(auth_client, observe_project, [f"s{i}" for i in range(501)])
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert (
        post(auth_client, observe_project, []).status_code
        == status.HTTP_400_BAD_REQUEST
    )


def test_unknown_fields_are_refused(auth_client, observe_project):
    _topics.live(observe_project)
    response = post(auth_client, observe_project, ["s1"], nope=1)
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_topics_not_live_is_409(auth_client, observe_project):
    from tracer.models.topics import TopicConfig

    response = post(auth_client, observe_project, ["s1"])
    assert response.status_code == status.HTTP_409_CONFLICT
    TopicConfig.objects.create(
        project=observe_project, enabled=True, status=TopicConfigStatus.BACKFILLING
    )
    response = post(auth_client, observe_project, ["s1"])
    assert response.status_code == status.HTTP_409_CONFLICT
    assert (
        response.json().get("code") == "topics_off"
        or "topics_off" in response.content.decode()
    )


def test_switched_off_is_404(auth_client, observe_project, topics_on):
    _topics.live(observe_project)
    topics_on.TOPICS_TAB = False
    assert (
        post(auth_client, observe_project, ["s1"]).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_without_the_licence_is_402(auth_client, observe_project):
    _topics.live(observe_project)
    enterprise()
    response = post(auth_client, observe_project, ["s1"])
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED


def test_another_workspaces_project_is_404(
    auth_client, observe_project, organization, user
):
    other = _topics.elsewhere(organization, user)
    _topics.live(other)
    assert post(auth_client, other, ["s1"]).status_code == status.HTTP_404_NOT_FOUND


def test_viewers_can_read(observe_project, organization, workspace):
    _topics.live(observe_project)
    refunds = _topics.topic(observe_project, "Refunds")
    _read(observe_project, "s1", refunds)
    client = _topics.viewer(organization, workspace)
    response = post(client, observe_project, ["s1"])
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["topics"]["s1"][0]["name"] == "Refunds"
