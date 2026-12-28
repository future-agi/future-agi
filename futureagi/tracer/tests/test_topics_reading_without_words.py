"""A unit's reading without its words, for a screen that has them already
(GET /tracer/topics/transcript/?words=false): what the reading found, what
people say of it, and which trace each turn is that one of them names.

The turns are counted by ids alone and have to be the very ones the loaders
count, or a reading would point at another turn. The spans are real ones in
the test ClickHouse.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import TopicReadingVerdict
from tracer.services.topics import store, transcript
from tracer.tests._topics import live, switch_on
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_collector_delete import _trace

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights")
    return settings


def _ask(client, project, unit_id, **query):
    return client.get(
        "/tracer/topics/transcript/",
        {"project_id": str(project.id), "unit_id": unit_id, "lens": "want", **query},
    )


def _result(client, project, unit_id, **query) -> dict:
    response = _ask(client, project, unit_id, **query)
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _alone(client, project, unit_id, **query) -> dict:
    return _result(client, project, unit_id, words="false", **query)


def _turns(result) -> list[tuple]:
    return [(e["turn"], e["trace_id"], e["started_at"]) for e in result["exchanges"]]


def _found(project, unit_id, *, unit="sessions", broke=2, quoted=(1,)):
    return store.upsert_fact(
        project,
        unit,
        unit_id,
        reading_mode="model",
        failure_present=True,
        failure_mode="claimed it was done",
        broke_turn=broke,
        started_at=timezone.now() - timedelta(hours=1),
        lens_readings={"short": {"answer": "It was not done.", "label": "Not done"}},
        quotes=[{"quote": "Where is my money?", "turn": turn} for turn in quoted],
    )


def _never(monkeypatch, name="load_turns"):
    def asked(*args, **kwargs):
        raise AssertionError(f"{name} was called")

    monkeypatch.setattr(transcript, name, asked)


def test_the_turns_it_names_are_those_of_the_conversation_read_whole(
    observe_project, auth_client, user, monkeypatch
):
    live(observe_project)
    session_id = str(uuid.uuid4())
    at = timezone.now() - timedelta(minutes=40)
    first = _trace(observe_project, session_id, minutes_ago=50)
    # A trace with two roots stands where the last of them began.
    twice = _trace(observe_project, session_id, minutes_ago=45, output="Wait.")
    _trace(observe_project, session_id, minutes_ago=30, trace_id=twice)
    # Two that began in the same instant.
    same = [_trace(observe_project, session_id, start_time=at) for _ in "ab"]
    last = _trace(observe_project, session_id, minutes_ago=20)
    fact = _found(observe_project, session_id, broke=4, quoted=(1, 2))
    TopicReadingVerdict.objects.create(
        project=observe_project,
        lens="want",
        fact=fact,
        actor=user,
        verdict="wrong",
        broke_turn=5,
        read_at=fact.read_at,
    )
    whole = _result(auth_client, observe_project, session_id)
    assert [turn for turn, *_ in _turns(whole)] == [1, 2, 3, 4, 5]
    order = [trace_id for _, trace_id, _ in _turns(whole)]
    assert (order[0], set(order[1:3])) == (first, set(same))
    assert order[3:] == [twice, last]

    _never(monkeypatch)
    alone = _alone(auth_client, observe_project, session_id)

    # Where it broke, its quotes, and the turn a person says.
    assert _turns(alone) == [one for one in _turns(whole) if one[0] != 3]
    assert (alone["turns"], alone["timeline"]) == ([], [])
    assert (alone["text_missing"], alone["content_unavailable"]) == (False, False)
    kept = ("diagnosis", "verdicts", "topic", "outcome", "chips", "links", "started_at")
    assert {k: alone[k] for k in kept} == {k: whole[k] for k in kept}
    every = _alone(auth_client, observe_project, session_id, all_traces="true")
    assert _turns(every) == _turns(whole)


def test_a_deleted_conversation_tells_nothing_of_its_reading(
    observe_project, auth_client, monkeypatch
):
    live(observe_project)
    session_id = str(uuid.uuid4())
    _found(observe_project, session_id)
    _never(monkeypatch)
    monkeypatch.setattr(transcript, "was_deleted", lambda *args: True)

    response = _ask(auth_client, observe_project, session_id, words="false")

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert "Not done" not in response.content.decode()


def test_a_reading_outlives_the_words_it_was_made_of(observe_project, auth_client):
    live(observe_project)
    session_id = str(uuid.uuid4())
    _found(observe_project, session_id)

    alone = _alone(auth_client, observe_project, session_id)

    assert (alone["text_missing"], alone["exchanges"]) == (True, [])
    assert alone["diagnosis"]["title"] == "Not done"
    assert alone["reading"]["quotes"] == ["Where is my money?"]


def test_a_session_nobody_read_lists_its_traces_and_claims_nothing(
    observe_project, auth_client
):
    live(observe_project)
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)

    alone = _alone(auth_client, observe_project, session_id, all_traces="true")

    assert alone["diagnosis"] is None
    assert [one["trace_id"] for one in alone["exchanges"]] == [trace_id]
    unknown = _ask(auth_client, observe_project, str(uuid.uuid4()), words="false")
    assert unknown.status_code == status.HTTP_404_NOT_FOUND


def test_more_traces_than_are_counted(observe_project, auth_client, monkeypatch):
    """The reading is still told, but no trace is guessed for its turns; a
    list that would silently be a part of them is refused."""
    live(observe_project)
    session_id = str(uuid.uuid4())
    for minutes in (30, 20):
        _trace(observe_project, session_id, minutes_ago=minutes)
    _found(observe_project, session_id)
    monkeypatch.setattr(transcript, "MOST_EXCHANGES", 1)

    alone = _alone(auth_client, observe_project, session_id)
    assert alone["diagnosis"]["title"] == "Not done"
    assert (alone["exchanges"], alone["text_missing"]) == ([], False)

    refused = _ask(
        auth_client, observe_project, session_id, words="false", all_traces="true"
    )
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.json()["code"] == "too_many_traces"


def test_ids_that_cannot_be_read_say_so(observe_project, auth_client, monkeypatch):
    live(observe_project)
    session_id = str(uuid.uuid4())
    _found(observe_project, session_id)

    def down(*args):
        raise RuntimeError("ClickHouse is not there")

    monkeypatch.setattr(transcript, "load_exchanges", down)
    response = _ask(auth_client, observe_project, session_id, words="false")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "Not done" not in response.content.decode()


def test_a_run_is_one_turn_and_a_deleted_one_is_gone(
    observe_project, auth_client, monkeypatch
):
    live(observe_project, unit="traces")
    trace_id = _trace(observe_project, None)
    _found(observe_project, trace_id, unit="traces", broke=1)
    _never(monkeypatch)

    alone = _alone(auth_client, observe_project, trace_id)
    assert [(e["turn"], e["trace_id"]) for e in alone["exchanges"]] == [(1, trace_id)]
    assert alone["links"]["session_url"] is None

    unknown = _ask(auth_client, observe_project, str(uuid.uuid4()), words="false")
    assert unknown.status_code == status.HTTP_404_NOT_FOUND
    monkeypatch.setattr(transcript, "was_deleted", lambda *args: True)
    gone = _ask(auth_client, observe_project, trace_id, words="false")
    assert gone.status_code == status.HTTP_404_NOT_FOUND
