"""Why a topic ends badly: POST /tracer/topics/<topic_id>/root-cause/ (E13).

A cause under a day old comes back with no model call unless `refresh` is
set. Otherwise the route needs the model gate (402), at least three units
that ended badly in the last 14 days (else an empty answer, no call), a place
in the organization's hourly bound of 30 (429) and credits; the read's spend
is charged as Topics credits. Viewers may not call it (403). An edition
without the Topics model code answers 403 feature_unavailable, and a model
failure 503.

The reader (write_root_cause), credits and charges are stubbed.
"""

from __future__ import annotations

import sys
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status

pytest.importorskip("ee.agenthub.topics")

from ee.agenthub.insights.llm import InsightModelError  # noqa: E402
from ee.agenthub.topics import root_cause as root_cause_module  # noqa: E402
from tracer.models.topics import Topic, TopicAssignment, TopicSessionFact  # noqa: E402
from tracer.tests._topics import live, switch_on, topic, viewer  # noqa: E402
from tracer.tests.test_instant_eval_insights_licensing import (  # noqa: E402
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise  # noqa: E402
from tracer.views.topics import sessions as sessions_view  # noqa: E402

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

CAUSE = {
    "text": "Refunds are marked done while the payment tool still says pending.",
    "evidence": [{"quote": "Your refund is done", "unit_id": "u1"}],
    "fix": "Check the tool reply before saying a refund is done.",
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    monkeypatch.setattr(sessions_view, "credits_refused", lambda *args, **kwargs: None)
    cache.clear()
    yield settings
    cache.clear()


class Reader:
    """The stubbed reader and the charges made."""

    def __init__(self, monkeypatch):
        self.calls = []
        self.charged = []
        self.raises = None
        monkeypatch.setattr(root_cause_module, "write_root_cause", self.write)
        monkeypatch.setattr(sessions_view, "charge", self.charge)

    def write(self, project, topic, summaries, *, spend):
        self.calls.append({"topic": str(topic.id), "summaries": summaries})
        if self.raises:
            raise self.raises
        out = {**CAUSE, "as_of": timezone.now().isoformat()}
        Topic.all_objects.filter(id=topic.id).update(root_cause=out)
        return out

    def charge(self, organization, spend, source, source_id, *, workspace_id=None):
        self.charged.append((source, str(source_id)))


@pytest.fixture
def reader(monkeypatch):
    return Reader(monkeypatch)


def ended_badly(project, into, count, *, outcome="unresolved", days_ago=1):
    for n in range(count):
        at = timezone.now() - timedelta(days=days_ago, minutes=n)
        unit_id = f"{outcome}-{days_ago}-{n}"
        fact = TopicSessionFact.objects.create(
            project=project,
            unit="sessions",
            unit_id=unit_id,
            user_id="",
            started_at=at,
            last_seen_at=at,
            summary=f"Asked for a refund {n}",
            lens_readings={},
            outcome=outcome,
            sentiment=None,
            feeling="",
            failure_present=outcome != "resolved",
            failure_mode="said done while pending",
            signals={},
            no_tool=False,
            silent_failure=False,
            language="",
            quotes=[{"quote": "Your refund is done", "turn": 2}],
            broke_turn=2,
            metrics={},
            attrs={"prompt_version": "v2.4", "plan": "business"},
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


def ask(client, project, topic_id, refresh=False):
    return client.post(
        f"/tracer/topics/{topic_id}/root-cause/",
        {"project_id": str(project.id), "refresh": refresh},
        format="json",
    )


def test_reads_the_cause_from_failing_units_and_charges_it(
    auth_client, observe_project, reader
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    ended_badly(observe_project, refunds, 3)
    ended_badly(observe_project, refunds, 2, outcome="resolved")
    # Older than 14 days: not read.
    ended_badly(observe_project, refunds, 2, days_ago=20)

    response = ask(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["text"] == CAUSE["text"]
    assert result["evidence"] == CAUSE["evidence"]
    assert result["fix"] == CAUSE["fix"]
    assert result["why"] is None
    assert result["as_of"]
    [call] = reader.calls
    summaries = call["summaries"]
    assert len(summaries) == 3
    assert all(s["outcome"] == "unresolved" for s in summaries)
    assert summaries[0]["quotes"] == ["Your refund is done"]
    # Only the version keys reach the model, not every attribute.
    assert summaries[0]["attrs"] == {"prompt_version": "v2.4"}
    assert reader.charged == [("topics", f"root_cause:{refunds.id}")]


def test_a_cause_under_a_day_old_is_returned_without_a_call(
    auth_client, observe_project, reader
):
    live(observe_project)
    kept = {**CAUSE, "as_of": (timezone.now() - timedelta(hours=3)).isoformat()}
    refunds = topic(observe_project, "Refund status", root_cause=kept)
    ended_badly(observe_project, refunds, 3)

    response = ask(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["text"] == CAUSE["text"]
    assert reader.calls == []
    assert reader.charged == []


def test_refresh_reads_again(auth_client, observe_project, reader):
    live(observe_project)
    kept = {**CAUSE, "text": "Old", "as_of": timezone.now().isoformat()}
    refunds = topic(observe_project, "Refund status", root_cause=kept)
    ended_badly(observe_project, refunds, 3)

    response = ask(auth_client, observe_project, refunds.id, refresh=True)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["text"] == CAUSE["text"]
    assert len(reader.calls) == 1


def test_an_old_cause_is_read_again(auth_client, observe_project, reader):
    live(observe_project)
    kept = {**CAUSE, "as_of": (timezone.now() - timedelta(hours=30)).isoformat()}
    refunds = topic(observe_project, "Refund status", root_cause=kept)
    ended_badly(observe_project, refunds, 3)

    ask(auth_client, observe_project, refunds.id)

    assert len(reader.calls) == 1


def test_too_few_units_that_ended_badly_answer_empty(
    auth_client, observe_project, reader
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    ended_badly(observe_project, refunds, 2)

    response = ask(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["text"] == ""
    assert result["evidence"] == []
    assert result["fix"] is None
    assert reader.calls == []
    assert reader.charged == []
    refunds.refresh_from_db()
    assert not refunds.root_cause


def test_past_the_hourly_bound_is_refused(
    auth_client, observe_project, reader, monkeypatch
):
    assert sessions_view.ROOT_CAUSES_PER_HOUR == 30
    monkeypatch.setattr(sessions_view, "ROOT_CAUSES_PER_HOUR", 1)
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    orders = topic(observe_project, "Order status")
    ended_badly(observe_project, refunds, 3)
    ended_badly(observe_project, orders, 3, outcome="escalated")

    assert ask(auth_client, observe_project, refunds.id).status_code == 200
    refused = ask(auth_client, observe_project, orders.id)

    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert len(reader.calls) == 1


def test_needs_the_model_gate(auth_client, observe_project, reader):
    enterprise("topics")
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    ended_badly(observe_project, refunds, 3)

    response = ask(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert reader.calls == []


def test_a_viewer_may_not_read_a_cause(
    organization, workspace, observe_project, reader
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    ended_badly(observe_project, refunds, 3)

    response = ask(viewer(organization, workspace), observe_project, refunds.id)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert reader.calls == []


def test_an_edition_without_the_reader_is_refused(
    auth_client, observe_project, reader, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    ended_badly(observe_project, refunds, 3)
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.root_cause", None)

    response = ask(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["code"] == "feature_unavailable"


def test_a_model_failure_is_a_retryable_error(auth_client, observe_project, reader):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    ended_badly(observe_project, refunds, 3)
    reader.raises = InsightModelError("no answer")

    response = ask(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "topics_unavailable"
    # What was spent before it failed is still charged.
    assert reader.charged == [("topics", f"root_cause:{refunds.id}")]


def test_needs_topics_live(auth_client, observe_project, reader):
    refunds = topic(observe_project, "Refund status")
    response = ask(auth_client, observe_project, refunds.id)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"
