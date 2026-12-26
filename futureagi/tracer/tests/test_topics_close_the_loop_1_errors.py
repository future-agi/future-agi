"""A topic's errors: GET /tracer/topics/<topic_id>/errors/ (E16).

Counts the topic's sessions in the window and those whose reading carried an
error (``metrics.error_count`` above 0; 0, null and missing don't count),
says whether it fails silently (no errors, yet sessions ended badly), and
links the Error Feed issue that holds most of the erroring traces, after
its merges. A failed ClickHouse read drops only the link. The route needs
the topics entitlement, answers 404 while Topics is off or for a project or
topic the caller can't read, and 409 until Topics is live. Viewers may read.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicConfigStatus,
    TopicSessionFact,
    TopicStatus,
)
from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

READER = "tracer.views.topics.errors.get_reader"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


def read(client, project, topic_id, **query):
    return client.get(
        f"/tracer/topics/{topic_id}/errors/",
        {"project_id": str(project.id), **query},
    )


def sid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def tid(n: int) -> str:
    return f"11111111-0000-4000-8000-{n:012d}"


def sorted_into(
    project,
    into: Topic,
    unit_id: str,
    *,
    unit="sessions",
    days_ago=1,
    outcome="resolved",
    metrics=None,
) -> TopicSessionFact:
    """A reading of ``unit_id`` sorted into ``into`` ``days_ago`` days back."""
    at = timezone.now() - timedelta(days=days_ago)
    fact = TopicSessionFact.objects.create(
        project=project,
        unit=unit,
        unit_id=unit_id,
        user_id="",
        started_at=at,
        last_seen_at=at,
        summary="Asked where a refund is",
        lens_readings={},
        outcome=outcome,
        sentiment=None,
        feeling="",
        failure_present=False,
        failure_mode="",
        signals={},
        no_tool=False,
        silent_failure=False,
        language="",
        quotes=[],
        broke_turn=None,
        metrics={} if metrics is None else metrics,
        attrs={},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )
    TopicAssignment.objects.create(
        project=project,
        lens=into.lens,
        fact=fact,
        unit_id=unit_id,
        started_at=at,
        topic=into,
        distance=0.1,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    return fact


def trace_into(project, into: Topic, n: int, **fields) -> TopicSessionFact:
    """Trace ``n`` of a traces project, sorted into ``into``."""
    return sorted_into(project, into, tid(n), unit="traces", **fields)


def erroring(n: int = 1) -> dict:
    return {"error_count": n}


def feed_issue(project, cluster_id: str, trace_ids: list[str], **fields):
    group = TraceErrorGroup.objects.create(
        project=project, cluster_id=cluster_id, error_type="scan_issue", **fields
    )
    for trace_id in trace_ids:
        ErrorClusterTraces.objects.create(cluster=group, trace_id=trace_id)
    return group


def reader_returning(roots_by_session):
    """A stand-in for ``get_reader()``: each session's traces, or a raise
    when given an exception. Records each call."""
    calls = []

    class Reader:
        def root_ids_by_session_ids(self, session_ids, **kwargs):
            calls.append({"session_ids": list(session_ids), **kwargs})
            if isinstance(roots_by_session, Exception):
                raise roots_by_session
            return [
                SimpleNamespace(trace_id=trace_id, trace_session_id=session_id)
                for session_id in session_ids
                for trace_id in roots_by_session.get(session_id, [])
            ]

    @contextmanager
    def get_reader():
        yield Reader()

    get_reader.calls = calls
    return get_reader


def test_counts_only_the_window_s_facts_that_carried_an_error(
    auth_client, observe_project, monkeypatch
):
    live(observe_project, unit="traces")
    refunds = topic(observe_project, "Refund status")
    trace_into(observe_project, refunds, 1, metrics=erroring(2))
    trace_into(observe_project, refunds, 2, metrics={"error_count": 0})
    trace_into(observe_project, refunds, 3, metrics={"error_count": None})
    trace_into(observe_project, refunds, 4, metrics={})
    # Outside the default seven days: not counted at all.
    trace_into(observe_project, refunds, 5, days_ago=20, metrics=erroring(4))
    # Another topic's trace.
    billing = topic(observe_project, "Billing")
    trace_into(observe_project, billing, 6, metrics=erroring())
    # A traces project reads no sessions from ClickHouse.
    fake = reader_returning({})
    monkeypatch.setattr(READER, fake)

    response = read(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "sessions": 4,
        "sessions_with_errors": 1,
        "silent": False,
        "error_feed_url": None,
    }
    assert fake.calls == []


def test_a_merged_topic_reports_its_target(auth_client, observe_project):
    live(observe_project, unit="traces")
    target = topic(observe_project, "Refund status")
    merged = topic(
        observe_project,
        "Where is my refund",
        status=TopicStatus.MERGED,
        merged_into=target,
    )
    trace_into(observe_project, target, 1, metrics=erroring())
    trace_into(observe_project, target, 2)

    response = read(auth_client, observe_project, merged.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["sessions"] == 2
    assert result["sessions_with_errors"] == 1


@pytest.mark.parametrize(
    ("facts", "silent"),
    [
        # Nothing errored, and one ended badly: silent.
        ([("resolved", {}), ("unresolved", {"error_count": 0})], True),
        ([("abandoned", {})], True),
        # No sessions at all.
        ([], False),
        # Errors exist.
        ([("unresolved", {"error_count": 3})], False),
        # Nothing errored, and nothing ended badly.
        ([("resolved", {}), ("unclear", {})], False),
    ],
)
def test_silent_needs_no_errors_and_a_session_that_ended_badly(
    auth_client, observe_project, facts, silent
):
    live(observe_project, unit="traces")
    refunds = topic(observe_project, "Refund status")
    for n, (outcome, metrics) in enumerate(facts, start=1):
        trace_into(observe_project, refunds, n, outcome=outcome, metrics=metrics)

    response = read(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["silent"] is silent


def test_traces_link_the_issue_holding_most_traces_after_its_merges(
    auth_client, observe_project
):
    live(observe_project, unit="traces")
    refunds = topic(observe_project, "Refund status")
    for n in (1, 2, 3):
        trace_into(observe_project, refunds, n, metrics=erroring())
    # One trace in a small issue, two in a larger one that was merged on.
    feed_issue(observe_project, "TH-1", [tid(1)])
    survivor = feed_issue(observe_project, "TH-3", [])
    merged = feed_issue(observe_project, "TH-2", [tid(2), tid(3)])
    merged.redirect_to = survivor
    merged.save(update_fields=["redirect_to"])
    # A deleted issue holding every trace: never linked.
    feed_issue(observe_project, "OLD-1", [tid(1), tid(2), tid(3)], deleted=True)

    response = read(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["error_feed_url"] == "/dashboard/error-feed/TH-3"


def test_no_link_when_no_issue_holds_the_traces(auth_client, observe_project):
    live(observe_project, unit="traces")
    refunds = topic(observe_project, "Refund status")
    trace_into(observe_project, refunds, 1, metrics=erroring())
    feed_issue(observe_project, "TH-9", [tid(99)])

    response = read(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["sessions_with_errors"] == 1
    assert result["error_feed_url"] is None


def test_sessions_are_mapped_to_their_traces(auth_client, observe_project, monkeypatch):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    sorted_into(observe_project, refunds, sid(1), metrics=erroring())
    sorted_into(observe_project, refunds, sid(2), metrics={"error_count": 0})
    feed_issue(observe_project, "TH-7", [tid(10), tid(11)])
    fake = reader_returning({sid(1): [tid(10), tid(11)]})
    monkeypatch.setattr(READER, fake)

    response = read(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "sessions": 2,
        "sessions_with_errors": 1,
        "silent": False,
        "error_feed_url": "/dashboard/error-feed/TH-7",
    }
    # Only the erroring session is looked up, bounded, in this project.
    [call] = fake.calls
    assert call["session_ids"] == [sid(1)]
    assert call["project_id"] == str(observe_project.id)
    assert call["limit"] == 5000
    assert call["deadline"] is not None


@pytest.mark.parametrize(
    "failure",
    [ReadDeadlineExceeded("read deadline exceeded"), RuntimeError("down")],
)
def test_a_failed_trace_read_drops_only_the_link(
    auth_client, observe_project, monkeypatch, failure
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    sorted_into(observe_project, refunds, sid(1), metrics=erroring())
    feed_issue(observe_project, "TH-7", [tid(10)])
    monkeypatch.setattr(READER, reader_returning(failure))

    response = read(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "sessions": 1,
        "sessions_with_errors": 1,
        "silent": False,
        "error_feed_url": None,
    }


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        ("2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z", "Start must be before end."),
        ("2026-12-09T00:00:00Z", "2026-12-01T00:00:00Z", "Start must be before end."),
        (
            "2026-08-01T00:00:00Z",
            "2026-12-01T00:00:00Z",
            "Pick a range of 3 months or less.",
        ),
    ],
)
def test_a_bad_range_is_refused(auth_client, observe_project, start, end, message):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    response = read(auth_client, observe_project, refunds.id, start=start, end=end)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert message in response.content.decode()


def test_conflicts_until_topics_is_live(auth_client, observe_project):
    refunds = topic(observe_project, "Refund status")
    # No settings yet.
    first = read(auth_client, observe_project, refunds.id)
    assert first.status_code == status.HTTP_409_CONFLICT, first.content
    assert first.json()["code"] == "topics_off"
    TopicConfig.objects.create(
        project=observe_project, enabled=False, status=TopicConfigStatus.OFF
    )
    off = read(auth_client, observe_project, refunds.id)
    assert off.status_code == status.HTTP_409_CONFLICT, off.content


def test_not_found_while_topics_is_off(auth_client, observe_project, topics_on):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    topics_on.TOPICS_TAB = False
    assert read(auth_client, observe_project, refunds.id).status_code == 404


def test_projects_and_topics_the_caller_cannot_read_are_not_found(
    auth_client, observe_project, organization, user
):
    live(observe_project)
    for hidden in (
        elsewhere(organization, user),
        elsewhere(Organization.objects.create(name="Elsewhere"), user),
    ):
        live(hidden)
        theirs = topic(hidden, "Refund status")
        response = read(auth_client, hidden, theirs.id)
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        # Their topic, asked through a project the caller can read.
        crossed = read(auth_client, observe_project, theirs.id)
        assert crossed.status_code == status.HTTP_404_NOT_FOUND, crossed.content
    unknown = read(auth_client, observe_project, uuid.uuid4())
    assert unknown.status_code == status.HTTP_404_NOT_FOUND


def test_a_viewer_may_read(organization, workspace, observe_project):
    live(observe_project, unit="traces")
    refunds = topic(observe_project, "Refund status")
    trace_into(observe_project, refunds, 1)

    response = read(viewer(organization, workspace), observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["sessions"] == 1
