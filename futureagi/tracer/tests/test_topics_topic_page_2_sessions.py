"""A topic's units: GET /tracer/topics/<topic_id>/sessions/ (E11).

kind=examples picks three cards that cover how the topic ends (failing ones
first, a second failing one unlike the first, then a resolved one), with the
ask and the reply read from the unit's text, falling back to the reading's
words when the text can't be read. kind=all pages newest first by a cursor;
kind=ended_badly adds 14 days of counts; kind=ids returns ids only. The
hub's filters narrow the units through ``scope.matching_unit_ids``. The
route needs the topics entitlement, answers 404 while Topics is off or for a
project or topic the caller can't read, and 409 until Topics is live.

The unit loaders and the scope are stubbed; readings are real rows.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from tracer.models.topics import TopicAssignment, TopicConfig, TopicSessionFact
from tracer.services.topics import transcript
from tracer.tests._topics import elsewhere, live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

FILTERS = [
    {
        "column_id": "model",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "gpt-5.1-mini",
        },
    }
]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


@pytest.fixture(autouse=True)
def no_texts(monkeypatch):
    """No unit text unless a test hands some in."""
    monkeypatch.setattr(transcript, "load_turns", lambda *args, **kwargs: {})


def sid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def reading(
    project,
    into,
    n: int,
    *,
    hours_ago: float = 1,
    outcome: str = "resolved",
    broke_turn=None,
    attrs=None,
    sub=None,
    quotes=None,
    want=None,
) -> TopicSessionFact:
    at = timezone.now() - timedelta(hours=hours_ago)
    fact = TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=sid(n),
        user_id=f"user-{n}",
        started_at=at,
        last_seen_at=at,
        summary=f"Summary {n}",
        lens_readings={"want": {"answer": want, "label": ""}} if want else {},
        outcome=outcome,
        sentiment=None,
        feeling="",
        failure_present=outcome != "resolved",
        failure_mode="",
        signals={},
        no_tool=False,
        silent_failure=False,
        language="",
        quotes=quotes or [],
        broke_turn=broke_turn,
        metrics={},
        attrs=attrs or {},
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
        unit_id=fact.unit_id,
        started_at=at,
        topic=into,
        sub_topic=sub,
        distance=0.1,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    return fact


def read(client, project, topic_id, **query):
    return client.get(
        f"/tracer/topics/{topic_id}/sessions/",
        {"project_id": str(project.id), **query},
    )


TEXT = "\n".join(
    [
        "[Turn 1] User: where is my refund",
        "Assistant: Let me check.",
        "",
        "[Turn 2] User: still nothing",
        "Tool refund.create {} -> ERROR pending",
        "Assistant: Your refund is done.",
    ]
)


def _examples_topic(project):
    refunds = topic(project, "Refund status")
    reading(
        project,
        refunds,
        1,
        hours_ago=1,
        outcome="unresolved",
        broke_turn=2,
        attrs={"prompt_version": "v2.4"},
    )
    # Same first chip and outcome as the first: not the second pick.
    reading(
        project,
        refunds,
        2,
        hours_ago=2,
        outcome="unresolved",
        attrs={"prompt_version": "v2.4"},
    )
    reading(
        project,
        refunds,
        3,
        hours_ago=3,
        outcome="escalated",
        broke_turn=2,
        attrs={"prompt_version": "v2.3"},
        want="Get my money back",
        quotes=[
            {"quote": "Where is my money?", "turn": 1},
            {"quote": "I can't help with that", "turn": 2},
        ],
    )
    reading(project, refunds, 4, hours_ago=4, outcome="resolved")
    reading(project, refunds, 5, hours_ago=5, outcome="partially_resolved")
    return refunds


def test_examples_cover_how_the_topic_ends(auth_client, observe_project, monkeypatch):
    live(observe_project)
    refunds = _examples_topic(observe_project)
    asked = []

    def load_turns(project_id, unit, unit_ids):
        asked.append(list(unit_ids))
        return {sid(1): {"content": TEXT, "trace_ids": [], "time": None}}

    monkeypatch.setattr(transcript, "load_turns", load_turns)

    response = read(auth_client, observe_project, refunds.id, kind="examples")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["total"] == 5
    assert result["next_cursor"] is None
    assert result["daily"] is None
    first, second, third = result["rows"]
    assert [first["unit_id"], second["unit_id"], third["unit_id"]] == [
        sid(1),
        sid(3),
        sid(4),
    ]
    assert [first["outcome"], second["outcome"], third["outcome"]] == [
        "unresolved",
        "escalated",
        "resolved",
    ]
    # Read from the unit's text: the ask and the reply of the turn it broke.
    assert first["ask"] == "where is my refund"
    assert first["broke_reply"] == "Your refund is done."
    assert first["broke_turn"] == 2
    assert first["chips"] == [
        {"key": "prompt_version", "label": "Prompt version", "value": "v2.4"}
    ]
    # No text for it: the reading's answer and the quote at the turn it broke.
    assert second["ask"] == "Get my money back"
    assert second["broke_reply"] == "I can't help with that"
    assert second["broke_turn"] == 2
    assert all(card["moved_out"] is False for card in result["rows"])
    # Its tool said ERROR pending: the card gives the transcript's reason.
    # The others have no text to read a tool reply from.
    assert [card["tool_failed"] for card in result["rows"]] == [True, False, False]
    assert asked == [[sid(1), sid(3), sid(4)]]


def test_a_tool_reply_that_says_the_step_did_not_happen_is_read_from_the_text():
    def said(reply):
        return transcript.tool_failed(
            transcript.parse_turns(
                f"User: refund it\nTool refund.create {{}} -> {reply}\n"
                "Assistant: Your refund is done."
            )
        )

    assert said("ERROR timeout") is True
    assert said('{"state": "pending"}') is True
    assert said('{"state": "issued"}') is False
    no_tools = transcript.parse_turns("User: hi\nAssistant: Hello")
    assert transcript.tool_failed(no_tools) is False


def test_a_calls_card_shows_the_reply_its_reading_quotes(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    caller, agent = "No, I paid 40.", "You get 90 back."
    quotes = {1: [agent, caller], 2: ["Where is my refund?", caller]}
    for n, said in quotes.items():
        reading(
            observe_project,
            refunds,
            n,
            hours_ago=n,
            outcome="unresolved",
            broke_turn=1,
            quotes=[{"quote": quote, "turn": 1} for quote in said],
        )
    call = "\n\n".join(
        [
            transcript.CALL_NOTE,
            "User: Where is my refund?",
            f"Assistant: {agent}",
            f"User: {caller}",
            "Assistant: Thank you for calling, goodbye.",
        ]
    )
    texts = {sid(n): {"content": call, "trace_ids": [], "time": None} for n in quotes}
    monkeypatch.setattr(transcript, "load_turns", lambda *args: texts)

    response = read(auth_client, observe_project, refunds.id, kind="examples")

    assert response.status_code == status.HTTP_200_OK, response.content
    # Where only the caller is quoted, neither the goodbye nor the caller's
    # words stand in for the reply that broke.
    assert {
        row["unit_id"]: (row["ask"], row["broke_reply"])
        for row in response.json()["result"]["rows"]
    } == {
        sid(1): ("Where is my refund?", agent),
        sid(2): ("Where is my refund?", ""),
    }


def test_examples_fall_back_to_the_reading_when_the_text_fails(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = _examples_topic(observe_project)

    def broken(*args, **kwargs):
        raise RuntimeError("clickhouse down")

    monkeypatch.setattr(transcript, "load_turns", broken)

    response = read(auth_client, observe_project, refunds.id, kind="examples")

    assert response.status_code == status.HTTP_200_OK, response.content
    first = response.json()["result"]["rows"][0]
    assert first["unit_id"] == sid(1)
    assert first["ask"] == "Summary 1"
    assert first["broke_reply"] == ""


def test_the_reply_where_it_broke_is_only_the_quote_at_that_turn(
    auth_client, observe_project
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    # The user's words, with no turn where it broke.
    reading(
        observe_project,
        refunds,
        1,
        hours_ago=1,
        outcome="resolved",
        quotes=[{"quote": "Where is my refund?", "turn": 1}],
    )
    # It broke at turn 3, but no quote was kept from that turn.
    reading(
        observe_project,
        refunds,
        2,
        hours_ago=2,
        outcome="unresolved",
        broke_turn=3,
        quotes=[{"quote": "Still nothing", "turn": 2}],
    )
    reading(
        observe_project,
        refunds,
        3,
        hours_ago=3,
        outcome="unresolved",
        broke_turn=2,
        quotes=[
            {"quote": "Still nothing", "turn": 1},
            {"quote": "Your refund is done.", "turn": "2"},
        ],
    )

    response = read(auth_client, observe_project, refunds.id, kind="all")

    assert response.status_code == status.HTTP_200_OK, response.content
    replies = {
        row["unit_id"]: row["broke_reply"] for row in response.json()["result"]["rows"]
    }
    assert replies == {sid(1): "", sid(2): "", sid(3): "Your refund is done."}


def test_a_one_exchange_unit_shows_its_reply_not_its_ask(auth_client, observe_project):
    """A call or a run is one exchange: the caller's question and the reply
    that broke are both quoted at turn 1. The card shows the reply, never the
    question again; a turn holding only the question has no reply."""
    live(observe_project)
    nurse = topic(observe_project, "Speak to a nurse")
    reading(
        observe_project,
        nurse,
        1,
        hours_ago=1,
        outcome="unresolved",
        broke_turn=1,
        quotes=[
            {"quote": "Can I talk to a nurse?", "turn": 1},
            {"quote": "Please call back during office hours.", "turn": 1},
        ],
    )
    reading(
        observe_project,
        nurse,
        2,
        hours_ago=2,
        outcome="unresolved",
        broke_turn=1,
        quotes=[{"quote": "Can I talk to a nurse?", "turn": 1}],
    )

    response = read(auth_client, observe_project, nurse.id, kind="all")

    assert response.status_code == status.HTTP_200_OK, response.content
    replies = {
        row["unit_id"]: row["broke_reply"] for row in response.json()["result"]["rows"]
    }
    assert replies == {sid(1): "Please call back during office hours.", sid(2): ""}


def test_all_pages_newest_first_by_cursor(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    for n in range(1, 6):
        reading(observe_project, refunds, n, hours_ago=n)

    seen, cursor, pages = [], None, 0
    while True:
        query = {"kind": "all", "page_size": 2}
        if cursor:
            query["cursor"] = cursor
        response = read(auth_client, observe_project, refunds.id, **query)
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["total"] == 5
        seen += [row["unit_id"] for row in result["rows"]]
        cursor = result["next_cursor"]
        pages += 1
        if not cursor:
            break

    assert pages == 3
    assert seen == [sid(n) for n in range(1, 6)]


def test_a_bad_cursor_is_refused(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    response = read(auth_client, observe_project, refunds.id, cursor="not-a-cursor")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_ended_badly_counts_fourteen_days(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    reading(observe_project, refunds, 1, hours_ago=24, outcome="escalated")
    reading(observe_project, refunds, 2, hours_ago=72, outcome="unresolved")
    reading(observe_project, refunds, 3, hours_ago=240, outcome="abandoned")
    reading(observe_project, refunds, 4, hours_ago=24, outcome="resolved")

    response = read(
        auth_client, observe_project, refunds.id, kind="ended_badly", page_size=0
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    # The window's own units that ended badly; the 10-day-old one is not in it.
    assert result["total"] == 2
    assert result["rows"] == []
    daily = result["daily"]
    assert len(daily) == 14
    assert [day["this_week"] for day in daily] == [False] * 7 + [True] * 7
    today = timezone.now().astimezone(UTC).date()
    assert daily[-1]["date"] == today.isoformat()
    by_day = {day["date"]: day["sessions"] for day in daily}
    for hours in (24, 72, 240):
        when = (timezone.now() - timedelta(hours=hours)).astimezone(UTC).date()
        assert by_day[when.isoformat()] >= 1
    assert sum(by_day.values()) == 3


def test_sub_topic_and_outcome_narrow_the_units(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    late = topic(observe_project, "Late refunds", parent=refunds)
    reading(observe_project, refunds, 1, outcome="unresolved", sub=late)
    reading(observe_project, refunds, 2, outcome="abandoned")
    reading(observe_project, refunds, 3, outcome="resolved", sub=late)

    sub = read(auth_client, observe_project, refunds.id, sub_topic_id=str(late.id))
    assert sub.json()["result"]["total"] == 2

    unresolved = read(auth_client, observe_project, refunds.id, outcome="unresolved")
    assert sorted(r["unit_id"] for r in unresolved.json()["result"]["rows"]) == [
        sid(1),
        sid(2),
    ]


def test_ids_returns_unit_ids_newest_first(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    for n in range(1, 4):
        reading(observe_project, refunds, n, hours_ago=n)

    response = read(auth_client, observe_project, refunds.id, kind="ids", limit=2)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["total"] == 3
    assert result["ids"] == [sid(1), sid(2)]


def test_ids_count_how_all_of_the_list_ended(auth_client, observe_project):
    """The counts stand beside each choice of an outcome, so they are those of
    the whole list, also while a part of it is chosen."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    ends = ["unresolved", "unresolved", "abandoned", "partially_resolved", "resolved"]
    for n, outcome in enumerate(ends, start=1):
        reading(observe_project, refunds, n, hours_ago=n, outcome=outcome)
    every = {
        "resolved": 1,
        "partial": 1,
        "escalated": 0,
        "unresolved": 3,
        "unclear": 0,
    }

    def ids(**query) -> dict:
        response = read(auth_client, observe_project, refunds.id, kind="ids", **query)
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["result"]

    assert "outcomes" not in ids()
    chosen = ids(outcome="unresolved", outcomes="true")
    assert (chosen["total"], chosen["outcomes"]) == (3, every)
    assert ids(ended_badly="true", outcomes="true")["outcomes"] == every


def test_filters_go_through_the_scope(auth_client, observe_project, monkeypatch):
    from tracer.services.topics import scope

    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    reading(observe_project, refunds, 1)
    reading(observe_project, refunds, 2)
    calls = []

    def matching_unit_ids(project_id, unit, filters, window, limit=50000):
        calls.append((project_id, unit, filters))
        return {sid(2)}

    monkeypatch.setattr(scope, "matching_unit_ids", matching_unit_ids)
    monkeypatch.setattr(scope, "bound_filters", lambda request, filters: filters)

    response = read(
        auth_client, observe_project, refunds.id, filters=json.dumps(FILTERS)
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["total"] == 1
    assert [row["unit_id"] for row in result["rows"]] == [sid(2)]
    [(project_id, unit, filters)] = calls
    assert project_id == str(observe_project.id)
    assert unit == "sessions"
    assert filters[0]["column_id"] == "model"


def test_conflicts_until_topics_is_live(auth_client, observe_project):
    refunds = topic(observe_project, "Refund status")
    assert read(auth_client, observe_project, refunds.id).status_code == 409
    TopicConfig.objects.create(project=observe_project, enabled=False, status="off")
    off = read(auth_client, observe_project, refunds.id)
    assert off.status_code == status.HTTP_409_CONFLICT
    assert off.json()["code"] == "topics_off"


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
        assert read(auth_client, hidden, theirs.id).status_code == 404
        assert read(auth_client, observe_project, theirs.id).status_code == 404
    assert read(auth_client, observe_project, uuid.uuid4()).status_code == 404


def test_not_found_while_topics_is_off(auth_client, observe_project, topics_on):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    topics_on.TOPICS_TAB = False
    assert read(auth_client, observe_project, refunds.id).status_code == 404
