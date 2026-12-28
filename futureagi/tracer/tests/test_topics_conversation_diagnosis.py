"""What the conversation reader is told beside a unit's words: what its reading
found (``diagnosis``), when each exchange began and its trace (``exchanges``),
a tool call's parts, how much of each message the reading was given (``read``)
and where a message was cut (``cut``), on GET /tracer/topics/transcript/ and on
the rows of GET /tracer/topics/<topic_id>/sessions/.

The unit loaders are stubbed; readings are real rows.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import TopicSessionFact
from tracer.services.topics import transcript
from tracer.tests import test_topics_topic_page_2_sessions as listed
from tracer.tests import test_topics_topic_page_2_transcript as shown
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

SID = shown.SID
AT = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
CUT = "[4000 characters left out by this analysis]"
# Nothing of these may leave the server.
PERSON = "ana@example.com"
FOUND = {
    "outcome": "partially_resolved",
    "failure_present": True,
    "failure_mode": "claimed a refund that is pending",
    "feeling": "frustrated",
    "signals": {"left_mid": 1, "reasked": 1, "corrected": 0},
    "quotes": [
        {"quote": "it has been a week", "turn": 0},
        {"quote": "Your refund\n is done.", "turn": 2},
    ],
    "broke_turn": 2,
    "user_id": PERSON,
    "attrs": {
        "prompt_version": "v2.4",
        "user_id": PERSON,
        "user.id": PERSON,
        "session.id": SID,
        "gen_ai.span.kind": "CHAIN",
    },
    "embeddings": {"short": [0.125, 0.875]},
    "lens_readings": {
        "want": {
            "answer": "The user wanted the agent to refund an order",
            "label": "Refund an order",
        },
        "did": {"answer": "Said it was refunded", "label": "Refund"},
        "short": {
            "answer": "The agent said the refund was done while it was pending.",
            "label": "Refund claimed too early",
        },
        "feel": {"answer": "Annoyed by the wait", "label": ""},
    },
    "metrics": {
        "turns": 2,
        "duration_ms": 61000,
        "tokens": 900,
        "cost_usd": 0.0021,
        "error_count": 1,
        "traces": 2,
    },
}


@pytest.fixture
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


def _found(project, **changes) -> TopicSessionFact:
    fact = shown._reading(project, SID)
    for name, value in {**FOUND, **changes}.items():
        setattr(fact, name, value)
    fact.save()
    return fact


def _load(monkeypatch, text=shown.SESSION_TEXT, *, exchanges=None, deleted=False):
    def load_turns(project_id, unit, unit_ids, *, whole=False):
        if text is None:
            return {}
        return {
            SID: {
                "content": text,
                "trace_ids": ["t-1", "t-2"],
                "time": None,
                **({"said": [], "exchanges": exchanges or []} if whole else {}),
            }
        }

    monkeypatch.setattr(transcript, "load_turns", load_turns)
    monkeypatch.setattr(transcript, "was_deleted", lambda *args: deleted)


def _result(client, project) -> dict:
    response = shown.read(client, project, SID, lens="short")
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


# ─── A tool call's parts ─────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (
            ['Tool lookup_order {"id": 7} -> {"status": "open"}'],
            {"kind": "tool", "input": '{"id": 7}', "result": '{"status": "open"}'},
        ),
        # A name with a space is written as a JSON string.
        (
            ['Tool "look up" {} -> ok'],
            {"name": "look up", "input": "{}", "result": "ok"},
        ),
        # A failure's output goes below it.
        (
            ['Tool refund {"id": 7}', "  -> ERROR declined", '  -> {"why": "late"}'],
            {
                "status": "error",
                "input": '{"id": 7}',
                "error": "declined",
                "result": '{"why": "late"}',
            },
        ),
        # An input that holds an arrow of its own keeps it.
        (
            ['Tool move {"to": "a -> b"}', "  -> moved"],
            {"input": '{"to": "a -> b"}', "result": "moved"},
        ),
        (['Tool ping {"to": "a -> b"}', "  ->"], {"input": '{"to": "a -> b"}'}),
        (["Tool note {}"], {"input": "{}", "result": ""}),
        # A step of the agent itself is no tool: it has a kind, not an input.
        (
            ["Step answer (turn) -> ERROR timed out"],
            {
                "kind": "step",
                "step_kind": "turn",
                "input": "",
                "status": "error",
                "error": "timed out",
            },
        ),
    ],
)
def test_a_tool_call_is_told_in_its_parts(lines, expected):
    text = "\n".join(["[Turn 1] User: go", *lines, "Assistant: ok"])

    tool = next(m for m in transcript.parse_turns(text) if m["role"] == "tool")

    blank = {
        "status": "ok",
        "kind": "tool",
        "step_kind": "",
        "input": "",
        "result": "",
        "error": "",
    }
    assert tool["tool"] == {**blank, "name": tool["tool"]["name"], **expected}


# ─── What the reading was given, and what the drawer is sent ─────────────────
def test_each_message_says_how_much_of_it_was_read():
    long = "word " * 900
    text = "\n".join(
        [
            "[Turn 1] User: first",
            f"Assistant: {long[:600]} {CUT}",
            "[… 1 turns omitted …]",
            "[Turn 3] User: last",
            "Assistant: bye",
        ]
    )
    said = [("first", long), ("second", "in between"), ("last", "bye")]

    turns = transcript.whole_messages(transcript.parse_turns(text), said)

    assert [(m["turn"], m["role"], m["read"]) for m in turns] == [
        (1, "user", "whole"),
        # Shown whole here, though the model read only its start.
        (1, "agent", "part"),
        (2, "user", "none"),
        (2, "agent", "none"),
        (3, "user", "whole"),
        (3, "agent", "whole"),
    ]
    assert turns[1]["text"] == long.strip()
    assert {m["cut"] for m in turns} == {None}


def test_a_message_longer_than_is_sent_says_where_it_was_cut(monkeypatch):
    monkeypatch.setattr(transcript, "WHOLE_CHARS", 100)
    reply = "all of it " * 30
    said = [("ask", reply), ("more", reply)]
    text = f"[Turn 1] User: ask\nAssistant: {' '.join(reply.split())}"

    turns = transcript.whole_messages(transcript.parse_turns(text), said)

    assert [(m["turn"], m["role"], m["cut"]) for m in turns] == [
        (1, "user", None),
        (1, "agent", 100),
        (2, "user", None),
        (2, "agent", 100),
    ]
    assert len(turns[1]["text"]) == 100


# ─── The transcript's diagnosis ──────────────────────────────────────────────
@pytest.mark.django_db
def test_the_transcript_tells_what_its_reading_found(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    fact = _found(observe_project)
    _load(
        monkeypatch,
        exchanges=[
            {"trace_id": "t-1", "time": AT, "latency_ms": 1200},
            {"trace_id": "t-2", "time": AT + timedelta(minutes=1), "latency_ms": None},
        ],
    )

    result = _result(auth_client, observe_project)

    assert result["diagnosis"] == {
        "by_model": True,
        "failure_present": True,
        "title": "Refund claimed too early",
        "sentence": "The agent said the refund was done while it was pending.",
        "mode": "claimed a refund that is pending",
        "wanted": "The user wanted the agent to refund an order",
        "wanted_label": "Refund an order",
        "did": "Said it was refunded",
        "feeling": "frustrated",
        "feeling_words": "Annoyed by the wait",
        "signals": ["reasked", "left_mid"],
        # As they are stored, with the exchange each was noted under.
        "quotes": [
            {"text": "it has been a week", "turn": 0},
            {"text": "Your refund\n is done.", "turn": 2},
        ],
        "broke_turn": 2,
        "read_at": fact.read_at.isoformat(),
        "metrics": {
            "turns": 2,
            "duration_ms": 61000,
            "tokens": 900,
            "cost_usd": 0.0021,
            "error_count": 1,
        },
        "evals": [],
    }
    base = f"/dashboard/observe/{observe_project.id}/trace"
    assert result["exchanges"] == [
        {
            "turn": 1,
            "started_at": AT.isoformat(),
            "latency_ms": 1200,
            "trace_id": "t-1",
            "trace_url": f"{base}/t-1",
        },
        {
            "turn": 2,
            "started_at": (AT + timedelta(minutes=1)).isoformat(),
            "latency_ms": None,
            "trace_id": "t-2",
            "trace_url": f"{base}/t-2",
        },
    ]


@pytest.mark.django_db
def test_a_reading_that_found_no_failure_claims_none(
    topics_on, auth_client, observe_project, monkeypatch
):
    """What is stored under "Where it falls short" of a unit with no failure
    ("No problem") is no title of one."""
    live(observe_project)
    readings = {
        **FOUND["lens_readings"],
        "short": {"answer": "Nothing", "label": "No problem"},
    }
    _found(
        observe_project,
        failure_present=False,
        failure_mode="none",
        broke_turn=None,
        lens_readings=readings,
    )
    _load(monkeypatch)

    found = _result(auth_client, observe_project)["diagnosis"]

    assert (found["title"], found["sentence"], found["mode"]) == ("", "", "")
    assert found["failure_present"] is False
    assert found["did"] == "Said it was refunded"


@pytest.mark.django_db
def test_a_turn_named_by_a_reading_without_a_failure_did_not_break(
    topics_on, auth_client, observe_project, monkeypatch
):
    """An older reading can name a turn and quote its reply although it found
    no failure: the transcript and the card mark nothing as broken."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    fact = listed.reading(observe_project, refunds, 1, outcome="unresolved")
    changes = {**FOUND, "failure_present": False, "failure_mode": "none"}
    for name, value in changes.items():
        setattr(fact, name, value)
    fact.save()
    read = {"content": shown.SESSION_TEXT, "trace_ids": [], "time": None}
    monkeypatch.setattr(
        transcript,
        "load_turns",
        lambda *args, **kwargs: {fact.unit_id: {**read, "said": [], "exchanges": []}},
    )

    response = shown.read(auth_client, observe_project, fact.unit_id)
    result = response.json()["result"]

    assert result["diagnosis"]["broke_turn"] is None
    assert not any(message["broke"] for message in result["turns"])
    assert {entry["status"] for entry in result["timeline"]} == {"ok", "error"}

    for query in ({"kind": "all", "words": "true"}, {"kind": "examples"}):
        response = listed.read(auth_client, observe_project, refunds.id, **query)
        [row] = response.json()["result"]["rows"]
        assert (row["broke_turn"], row["diagnosis"]["broke_turn"]) == (None, None)
        assert [q["broke"] for q in row["diagnosis"]["quotes"]] == [False, False]
    # Without its text the card has no reply that broke either.
    response = listed.read(auth_client, observe_project, refunds.id, kind="all")
    [row] = response.json()["result"]["rows"]
    assert (row["broke_turn"], row["broke_reply"]) == (None, "")


@pytest.mark.django_db
def test_a_unit_read_without_a_model_has_only_its_numbers(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _found(observe_project, reading_mode="basic")
    _load(monkeypatch)

    found = _result(auth_client, observe_project)["diagnosis"]

    assert found["by_model"] is False and found["failure_present"] is False
    said = {
        name: found[name]
        for name in ("title", "sentence", "mode", "wanted", "did", "feeling")
    }
    assert set(said.values()) == {""}
    assert (found["signals"], found["quotes"], found["broke_turn"]) == ([], [], None)
    assert found["metrics"]["tokens"] == 900


@pytest.mark.django_db
def test_a_unit_with_no_reading_has_no_diagnosis(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _load(monkeypatch)

    assert _result(auth_client, observe_project)["diagnosis"] is None


@pytest.mark.django_db
def test_the_evals_of_a_unit_are_told_by_name(
    topics_on, auth_client, observe_project, monkeypatch
):
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig

    live(observe_project)
    template = EvalTemplate.no_workspace_objects.create(
        name="tone_check", organization=observe_project.organization
    )
    named = CustomEvalConfig.objects.create(
        name="Tone", eval_template=template, project=observe_project
    )
    _found(
        observe_project,
        evals={
            str(named.id): {"passed": False, "score": None, "label": None},
            # Of another project, or removed since: its name isn't known.
            "00000000-0000-4000-8000-0000000000ff": {"passed": True},
            "not-an-id": {"passed": True},
        },
    )
    _load(monkeypatch)

    assert _result(auth_client, observe_project)["diagnosis"]["evals"] == [
        {"name": "Tone", "passed": False, "score": None, "label": ""}
    ]


# ─── What must never be sent ─────────────────────────────────────────────────
@pytest.mark.django_db
def test_whose_conversation_it_is_is_never_sent(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _found(observe_project)
    _load(monkeypatch)

    body = shown.read(auth_client, observe_project, SID).content.decode()

    assert PERSON not in body
    for name in ("user_id", "user.id", "embedding", "0.875", "gen_ai.span.kind"):
        assert name not in body
    assert '"session.id"' not in body


@pytest.mark.django_db
def test_nothing_of_a_deleted_unit_is_sent(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _found(observe_project)
    _load(monkeypatch, None, deleted=True)

    response = shown.read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "efund" not in response.content.decode()


@pytest.mark.django_db
def test_a_unit_whose_text_cannot_be_read_sends_no_turn_of_it(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _found(observe_project)
    monkeypatch.setattr(
        transcript,
        "load_turns",
        lambda *args, **kwargs: {
            SID: {
                "content": "",
                "trace_ids": [],
                "time": None,
                "content_unavailable": True,
                "said": [("the whole ask", "the whole reply")],
                "exchanges": [{"trace_id": "t-1", "time": AT, "latency_ms": 5}],
            }
        },
    )

    result = _result(auth_client, observe_project)

    assert result["content_unavailable"] is True
    assert (result["turns"], result["exchanges"]) == ([], [])
    assert result["diagnosis"]["title"] == "Refund claimed too early"
    assert "the whole" not in str(result)


# ─── The rows of a topic's list ──────────────────────────────────────────────
@pytest.mark.django_db
def test_a_row_says_which_quotes_are_in_the_reply_that_broke(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    fact = listed.reading(observe_project, refunds, 1, outcome="unresolved")
    for name, value in FOUND.items():
        setattr(fact, name, value)
    fact.save()
    asked = []

    def load_turns(project_id, unit, unit_ids, *, whole=False):
        asked.append(list(unit_ids))
        return {fact.unit_id: {"content": shown.SESSION_TEXT, "trace_ids": []}}

    monkeypatch.setattr(transcript, "load_turns", load_turns)

    def rows(**query):
        response = listed.read(auth_client, observe_project, refunds.id, **query)
        assert response.status_code == status.HTTP_200_OK, response.content
        assert '"embeddings"' not in response.content.decode()
        return response.json()["result"]["rows"]

    plain = rows(kind="all")[0]["diagnosis"]
    assert asked == []
    assert plain["title"] == "Refund claimed too early"
    # Not searched for: the row does not say.
    assert all("broke" not in quote for quote in plain["quotes"])

    for query in ({"kind": "all", "words": "true"}, {"kind": "examples"}):
        quotes = rows(**query)[0]["diagnosis"]["quotes"]
        assert [(q["text"], q["broke"]) for q in quotes] == [
            ("Your refund\n is done.", True),
            ("it has been a week", False),
        ]
    assert len(asked) == 2


@pytest.mark.parametrize(
    ("quote", "broke"),
    [
        ("Your refund\n is on its way", True),
        ("on its way.", True),
        # The user's word, which only begins one of the reply's.
        ("No", False),
        ("refund is on its w", False),
        # What redaction replaced: any words may stand there, but not alone.
        ("wrote to <EMAIL_ADDRESS> today", True),
        ("<EMAIL_ADDRESS>", False),
        ("<EMAIL_ADDR", False),
        ("已退款", True),
        ("nowhere", False),
    ],
)
def test_a_quote_is_in_the_reply_only_as_words_of_its_own(quote, broke):
    reply = (
        "Not a problem. Your refund is on its way.\n"
        "I wrote to ana@example.com today: 您的订单已退款了"
    )
    turns = [{"role": "agent", "text": reply, "broke": True}]

    found = transcript.in_broken_reply([{"text": quote, "turn": 1}], turns)

    assert found == [{"text": quote, "turn": 1, "broke": broke}]
    assert transcript.in_broken_reply(found, [])[0]["broke"] is False


@pytest.mark.django_db
def test_a_unit_marked_deleted_is_no_row(
    topics_on, auth_client, observe_project, monkeypatch
):
    from tracer.models.trace_session import TraceSession

    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    gone, kept = (TraceSession.objects.create(project=observe_project) for _ in "ab")
    for n, session in enumerate((gone, kept), start=1):
        fact = listed.reading(observe_project, refunds, n, hours_ago=n)
        TopicSessionFact.objects.filter(pk=fact.pk).update(unit_id=str(session.pk))
    TraceSession._base_manager.filter(pk=gone.pk).update(deleted=True)
    monkeypatch.setattr(transcript, "load_turns", lambda *args, **kwargs: {})

    for query in (
        {"kind": "all"},
        {"kind": "all", "words": "true"},
        {"kind": "examples"},
    ):
        response = listed.read(auth_client, observe_project, refunds.id, **query)
        [row] = response.json()["result"]["rows"]
        assert (row["unit_id"], row["summary"]) == (str(kept.pk), "Summary 2")
        assert row["diagnosis"] is not None
        assert "Summary 1" not in response.content.decode()


@pytest.mark.django_db
def test_a_list_whose_deletions_cannot_be_checked_says_so(
    topics_on, auth_client, observe_project, monkeypatch
):
    """Never a list with no words in it, nor one with words of a unit that may
    be gone: it can't be read right now."""
    from tracer.services import analysis_retention

    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    listed.reading(observe_project, refunds, 1)
    monkeypatch.setattr(transcript, "load_turns", lambda *args, **kwargs: {})

    def unreachable(*args, **kwargs):
        raise ConnectionError("down")

    monkeypatch.setattr(analysis_retention, "deleted_source_ids", unreachable)

    for query in (
        {"kind": "all"},
        {"kind": "all", "words": "true"},
        {"kind": "examples"},
    ):
        response = listed.read(auth_client, observe_project, refunds.id, **query)
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "topics_unavailable"
        assert "Summary 1" not in response.content.decode()
    # Only which there are, and how many: no word of any of them.
    ids = listed.read(auth_client, observe_project, refunds.id, kind="ids")
    assert ids.json()["result"]["ids"] == [listed.sid(1)]

    assert transcript.marked_deleted("p1", "sessions", [SID]) == {SID}
    assert transcript.marked_deleted("p1", "sessions", []) == set()


@pytest.mark.django_db
def test_a_list_opens_at_a_place_and_at_those_that_ended_badly(
    topics_on, auth_client, observe_project, monkeypatch
):
    """The order is that of kind=ids, so a place in it is a place here."""
    live(observe_project)
    monkeypatch.setattr(transcript, "load_turns", lambda *args, **kwargs: {})
    refunds = topic(observe_project, "Refund status")
    outcomes = ("resolved", "unresolved", "resolved", "abandoned", "escalated")
    for n, outcome in enumerate(outcomes, start=1):
        listed.reading(observe_project, refunds, n, hours_ago=n, outcome=outcome)

    def result(**query):
        response = listed.read(auth_client, observe_project, refunds.id, **query)
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["result"]

    ids = result(kind="ids")["ids"]
    page = result(kind="all", offset=2, page_size=2)
    assert [row["unit_id"] for row in page["rows"]] == ids[2:4]
    assert page["total"] == 5
    bad = result(kind="ids", ended_badly="true")
    assert bad["ids"] == [listed.sid(2), listed.sid(4), listed.sid(5)]
    assert bad["total"] == 3
    page = result(kind="all", ended_badly="true", offset=1)
    assert [row["unit_id"] for row in page["rows"]] == bad["ids"][1:]
    # The three examples cover how the topic ends, whatever the list shows.
    assert result(kind="examples", ended_badly="true")["total"] == 5


def test_the_time_of_an_exchange_is_told_with_its_zone():
    naive = timezone.make_naive(AT, UTC)

    told = transcript.exchanges("p1", [{"trace_id": "", "time": naive}, {}])

    assert told[0]["started_at"] == AT.isoformat()
    assert told[0]["trace_url"] is None
    assert told[1] == {
        "turn": 2,
        "started_at": None,
        "latency_ms": None,
        "trace_id": "",
        "trace_url": None,
    }
