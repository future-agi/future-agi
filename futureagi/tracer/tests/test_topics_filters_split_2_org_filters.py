"""The All projects filter fields: GET /tracer/topics/org-filter-fields/.

The view reads the System fields the caller's Observe projects share, in
the caller's organization and workspace only, over the past week by default
and at most 30 days. It needs the topics entitlement, answers 404 while
Topics is off, the last fields read (or 503) when the read runs out of
time, and keeps an answer for the hour; the sweep reads it ahead under the
same key.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.urls import path
from rest_framework import status

from tracer.serializers.topics_org_filters import (
    TopicsOrgFilterFieldsResponseSerializer,
)
from tracer.services.topics import scope
from tracer.tests._topics import elsewhere, switch_on
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.org_filters import TopicsOrgFilterFieldsView

# The route as the tracer URLs mount it, so this module doesn't depend on
# the shared URL list.
urlpatterns = [
    path(
        "tracer/topics/org-filter-fields/",
        TopicsOrgFilterFieldsView.as_view(),
        name="topics-org-filter-fields",
    ),
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

URL = "/tracer/topics/org-filter-fields/"
FIELDS = [
    {
        "column_id": "model",
        "label": "Model",
        "type": "string",
        "projects": 2,
        "values": [{"v": "gpt-5.1-mini", "count": 42}],
    },
    {
        "column_id": "latency",
        "label": "Latency",
        "type": "number",
        "projects": 2,
        "values": [],
    },
]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    cache.clear()
    yield settings
    cache.clear()


@pytest.fixture
def read(monkeypatch):
    calls = []

    def fields(project_ids, window):
        calls.append({"project_ids": sorted(project_ids), "window": window})
        return FIELDS

    monkeypatch.setattr(scope, "org_filter_fields", fields)
    return calls


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def test_lists_the_shared_fields(auth_client, observe_project, read):
    response = auth_client.get(URL)

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["result"] == {"fields": FIELDS}
    assert TopicsOrgFilterFieldsResponseSerializer(data=body).is_valid()
    assert read[0]["project_ids"] == [str(observe_project.id)]


def test_reads_only_observe_projects_the_caller_can_see(
    auth_client, observe_project, project, organization, user, read
):
    other_workspace = elsewhere(organization, user)

    response = auth_client.get(URL)

    assert response.status_code == status.HTTP_200_OK, response.content
    [call] = read
    assert str(observe_project.id) in call["project_ids"]
    # Another workspace's project, and a project that isn't Observe.
    assert str(other_workspace.id) not in call["project_ids"]
    assert str(project.id) not in call["project_ids"]


def test_the_past_week_by_default(auth_client, observe_project, read):
    before = datetime.now(UTC)
    assert auth_client.get(URL).status_code == status.HTTP_200_OK
    start, end = read[0]["window"]
    assert end - start == timedelta(days=7)
    assert end >= before - timedelta(seconds=5)


def test_a_range_that_ends_before_it_starts_is_refused(
    auth_client, observe_project, read
):
    end = datetime(2026, 12, 8, tzinfo=UTC)
    response = auth_client.get(
        URL, {"start": iso(end), "end": iso(end - timedelta(days=1))}
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "The date range ends before it starts." in response.content.decode()
    assert read == []


def test_a_long_range_reads_its_last_30_days(auth_client, observe_project, read):
    end = datetime(2026, 12, 8, tzinfo=UTC)
    response = auth_client.get(
        URL, {"start": iso(end - timedelta(days=90)), "end": iso(end)}
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    start, read_end = read[0]["window"]
    assert read_end == end
    assert start == end - timedelta(days=30)


def test_a_read_that_runs_out_of_time_is_a_503(
    auth_client, observe_project, monkeypatch
):
    def slow(project_ids, window):
        raise scope.ScopeUnavailable("Filter fields took too long to read.")

    monkeypatch.setattr(scope, "org_filter_fields", slow)
    response = auth_client.get(URL)
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "org_filter_fields_unavailable"


def test_a_read_that_fails_answers_the_last_fields_read(
    auth_client, observe_project, monkeypatch, read
):
    end = datetime(2026, 12, 8, 10, tzinfo=UTC)
    week = {"start": iso(end - timedelta(days=7)), "end": iso(end)}
    before = datetime.now(UTC)
    assert auth_client.get(URL, week).status_code == status.HTTP_200_OK
    after = datetime.now(UTC)
    asked = []

    def slow(project_ids, window):
        asked.append(window)
        raise scope.ScopeUnavailable("Filter fields took too long to read.")

    monkeypatch.setattr(scope, "org_filter_fields", slow)
    later = end + timedelta(hours=3)
    moved = {"start": iso(later - timedelta(days=7)), "end": iso(later)}
    response = auth_client.get(URL, moved)
    assert response.status_code == status.HTTP_200_OK, response.content
    # Marked as an earlier read's, with when it was.
    body = response.json()
    as_of = body["result"].pop("as_of")
    assert body["result"] == {"fields": FIELDS, "stale": True}
    assert before <= datetime.fromisoformat(as_of) <= after
    body["result"]["as_of"] = as_of
    assert TopicsOrgFilterFieldsResponseSerializer(data=body).is_valid()
    # Asked again, it answers the same without reading; Retry reads.
    assert auth_client.get(URL, moved).json() == body
    assert len(asked) == 1
    assert auth_client.get(URL, {**moved, "retry": "true"}).json() == body
    assert len(asked) == 2
    # Another range over the same projects has no last fields.
    response = auth_client.get(
        URL, {"start": iso(later - timedelta(days=1)), "end": iso(later)}
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_estimated_counts_say_so(auth_client, observe_project, monkeypatch):
    values = [
        {"v": "gpt-5.1-mini", "count": 150_000, "approximate": True},
        {"v": "claude", "count": 41},
    ]
    sampled = [{**FIELDS[0], "values": values}, FIELDS[1]]
    monkeypatch.setattr(scope, "org_filter_fields", lambda ids, window: sampled)
    body = auth_client.get(URL).json()
    assert body["result"] == {"fields": sampled}
    assert TopicsOrgFilterFieldsResponseSerializer(data=body).is_valid()


def test_a_second_request_is_served_from_the_cache(auth_client, observe_project, read):
    end = iso(datetime(2026, 12, 8, 10, tzinfo=UTC))
    start = iso(datetime(2026, 12, 1, 10, tzinfo=UTC))
    first = auth_client.get(URL, {"start": start, "end": end})
    again = auth_client.get(URL, {"start": start, "end": end})
    assert first.json()["result"] == again.json()["result"] == {"fields": FIELDS}
    assert len(read) == 1


# On the demo org every cold read of the fields under load ran past the
# statement cap (503). The sweep reads them ahead for the project sets All
# projects was read for, under the view's key, so the panel's first read of
# the hour reads no spans.
def test_the_fields_read_ahead_are_what_the_page_reads(
    auth_client, observe_project, read
):
    from tracer.services.topics import org_overview

    now = datetime(2026, 12, 8, 9, 20, tzinfo=UTC)
    (window,) = org_overview.hour_windows(now)
    organization_id = observe_project.organization_id
    # Never read on All projects: nothing to read ahead.
    assert org_overview.warm_filter_fields(organization_id, now) == 0
    assert read == []

    org_overview.note_read([observe_project], "prev7", [])
    assert org_overview.warm_filter_fields(organization_id, now) == 1
    assert read == [{"project_ids": [str(observe_project.id)], "window": window}]
    # Kept already: the next turn reads nothing.
    assert org_overview.warm_filter_fields(organization_id, now) == 0

    response = auth_client.get(URL, {"start": iso(window[0]), "end": iso(window[1])})
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {"fields": FIELDS}
    assert len(read) == 1


def test_a_read_ahead_that_fails_leaves_the_page_to_read(
    auth_client, observe_project, monkeypatch
):
    from tracer.services.topics import org_overview

    def slow(project_ids, window):
        raise scope.ScopeUnavailable("Filter fields took too long to read.")

    monkeypatch.setattr(scope, "org_filter_fields", slow)
    now = datetime(2026, 12, 8, 9, 20, tzinfo=UTC)
    org_overview.note_read([observe_project], "prev7", [])
    assert org_overview.warm_filter_fields(observe_project.organization_id, now) == 0


def test_is_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on, read
):
    topics_on.TOPICS_TAB = False
    assert auth_client.get(URL).status_code == status.HTTP_404_NOT_FOUND
    assert read == []


def test_needs_the_topics_entitlement(auth_client, observe_project, read):
    enterprise("turing_models")
    assert auth_client.get(URL).status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert read == []
