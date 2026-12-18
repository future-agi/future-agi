"""A person's edits reach every reader of the Topics store (F258).

A rename shows wherever a unit's topic is shown (``store.topics_for_units``,
the Sessions and Trace Topic column), and a merged topic's units resolve to
the topic it went into. Only what the contract guarantees is asserted here:
hidden topics reading as Other is requested of the store, not promised.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone
from rest_framework import status

store = pytest.importorskip("tracer.services.topics.store")

from tracer.tests._topics import live, switch_on, topic  # noqa: E402
from tracer.tests.test_instant_eval_insights_licensing import (  # noqa: E402
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

EDITS = "/tracer/topics/edits/"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch, observe_project):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    live(observe_project)
    return settings


def _unit(project, unit_id, topic_row):
    started = timezone.now() - timedelta(hours=2)
    fact = store.upsert_fact(
        project,
        "sessions",
        unit_id,
        started_at=started,
        last_seen_at=started,
        summary="Asked where the refund is.",
        lens_readings={"want": {"answer": "Refund status", "label": "Refund"}},
        outcome="resolved",
        failure_present=False,
        signals={},
        metrics={},
        attrs={},
        evals={},
        quotes=[],
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        read_at=datetime.now(tz=UTC),
    )
    store.assign(
        project,
        "want",
        fact,
        str(topic_row.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    return fact


def _post(client, project, op, **body):
    response = client.post(
        EDITS,
        {"project_id": str(project.id), "lens": "want", "op": op, **body},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def test_a_rename_shows_wherever_the_unit_is_shown(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    _unit(observe_project, "u1", refunds)

    _post(
        auth_client,
        observe_project,
        "rename",
        topic_ids=[str(refunds.id)],
        name="Money back",
    )

    found = store.topics_for_units(observe_project, ["u1"], ["want"])
    (shown,) = found["u1"]
    assert shown["topic_id"] == str(refunds.id)
    assert shown["name"] == "Money back"


def test_a_merged_topics_units_resolve_to_its_target(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    money = topic(observe_project, "Money back")
    _unit(observe_project, "u1", refunds)

    _post(
        auth_client,
        observe_project,
        "merge",
        topic_ids=[str(refunds.id)],
        into=str(money.id),
    )

    refunds.refresh_from_db()
    assert store.resolve_topic(refunds) == money
    window = (timezone.now() - timedelta(days=1), timezone.now())
    rows = store.assignments(
        observe_project, "want", window=window, topic_ids=[str(money.id)]
    )
    assert {row.unit_id for row in rows} == {"u1"}
