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

from tracer.models.topics import TopicConfigStatus
from tracer.services.topics import store
from tracer.tests import _topics
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.assignments import TopicAssignmentsLookupView

LOOKUP = "/tracer/topics/assignments/lookup/"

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
