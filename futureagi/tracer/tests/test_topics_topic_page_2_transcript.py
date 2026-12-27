"""One unit's conversation (tracer.services.topics.transcript and E12,
GET /tracer/topics/transcript/).

The unit text grammar comes from Insights' unit loaders: ``[Turn N] User:``,
``Tool name args -> output`` with ``  -> more`` continuation lines,
``Assistant:``, omitted-turn notes and the unread note. ``broke_turn`` is the
1-based ``[Turn N]`` exchange, so the agent reply of that exchange is where
it broke; trace text has no marker and counts as turn 1. The loaders are
stubbed; the store's readings are real rows.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import TopicAssignment, TopicSessionFact
from tracer.services.topics import transcript
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

SESSION_TEXT = "\n".join(
    [
        transcript.UNREAD_NOTE,
        "",
        "[Turn 1] User: where is my refund",
        "Assistant: Let me check that for you.",
        "",
        "[… 3 turns omitted …]",
        "",
        "[Turn 2] User: it has been a week",
        'Tool refund.create {"order": 7} -> ERROR pending',
        "  -> retry later",
        "Assistant: Your refund is done.",
    ]
)
TRACE_TEXT = "\n".join(
    [
        "User: cancel my plan",
        "Step lookup (tool) -> ok",
        "Assistant: Cancelled.",
    ]
)


# ─── parse_turns ─────────────────────────────────────────────────────────────
def test_session_text_becomes_messages_by_role():
    turns = transcript.parse_turns(SESSION_TEXT, unit="sessions", broke_turn=None)

    assert [m["role"] for m in turns] == ["user", "agent", "user", "tool", "agent"]
    assert [m["index"] for m in turns] == [0, 1, 2, 3, 4]
    assert [m["turn"] for m in turns] == [1, 1, 2, 2, 2]
    assert turns[0]["text"] == "where is my refund"
    # The unread note is dropped; the omitted turns sit before the next message.
    assert all(transcript.UNREAD_NOTE not in m["text"] for m in turns)
    assert turns[2]["omitted_before"] == 3
    assert [m["omitted_before"] for m in turns if m["index"] != 2] == [0, 0, 0, 0]


def _named(message) -> tuple[str, str]:
    """A call's name and status; its other parts are tested with the reader's
    other fields (test_topics_conversation_diagnosis)."""
    return message["tool"]["name"], message["tool"]["status"]


def test_a_tool_call_keeps_its_name_status_and_continuation():
    turns = transcript.parse_turns(SESSION_TEXT, unit="sessions")
    tool = turns[3]

    assert _named(tool) == ("refund.create", "error")
    assert tool["text"].startswith('refund.create {"order": 7} -> ERROR pending')
    assert tool["text"].endswith("-> retry later")


def test_an_error_on_a_continuation_line_marks_the_call():
    text = "\n".join(
        [
            "[Turn 1] User: hi",
            'Tool "lookup order" {"id": 1}',
            "  -> ERROR timeout",
            "Assistant: Done.",
        ]
    )
    turns = transcript.parse_turns(text, unit="sessions")

    assert _named(turns[1]) == ("lookup order", "error")


def test_broke_goes_on_the_agent_reply_of_that_exchange():
    turns = transcript.parse_turns(SESSION_TEXT, unit="sessions", broke_turn=2)

    broke = [m for m in turns if m["broke"]]
    assert [(m["role"], m["text"]) for m in broke] == [
        ("agent", "Your refund is done.")
    ]
    assert transcript.parse_turns(SESSION_TEXT, broke_turn=1)[1]["broke"] is True
    assert not any(
        m["broke"] for m in transcript.parse_turns(SESSION_TEXT, broke_turn=9)
    )


def test_trace_text_without_a_marker_is_turn_one():
    turns = transcript.parse_turns(TRACE_TEXT, unit="traces", broke_turn=1)

    assert [m["turn"] for m in turns] == [1, 1, 1]
    assert _named(turns[1]) == ("lookup", "ok")
    assert turns[2]["broke"] is True


def test_messages_are_clipped():
    turns = transcript.parse_turns("User: " + "x" * (transcript.TEXT_CHARS + 1000))
    assert len(turns[0]["text"]) == transcript.TEXT_CHARS


CODE = "def add(a, b):\n    return a + b\n\nprint(add(1, 2))"
# How the loaders say how much of a long message they left out.
CUT = "[4000 characters left out by this analysis]"


def test_messages_show_as_they_were_written():
    long = "\n".join(f"{n}. a step of the answer" for n in range(200))
    note = "[image attached: not visible to this analysis]"
    text = "\n".join(
        [
            f"[Turn 1] User: Add two numbers {note}",
            f"Assistant: {' '.join(CODE.split())}",
            "[Turn 2] User: Explain it",
            f"Assistant: {' '.join(long.split())[:600]} {CUT}",
            "[Turn 3] User: Thanks",
            "Assistant: You're welcome",
        ]
    )
    said = [("Add two\nnumbers", CODE), ("Explain it", long), ("Something else", "")]

    turns = transcript.whole_messages(transcript.parse_turns(text), said)

    assert [m["text"] for m in turns] == [
        f"Add two\nnumbers\n{note}",
        CODE,
        "Explain it",
        long,
        # What the loader holds for this exchange is another message.
        "Thanks",
        "You're welcome",
    ]


@pytest.mark.parametrize(
    ("read", "written"),
    [
        # A picture sent before the words about it.
        (
            "[image attached: not visible to this analysis] What is on it?",
            "[image attached: not visible to this analysis]\nWhat is on it?",
        ),
        # A long message whose middle the model is told was left out.
        (
            f"{'one step ' * 20}[90 characters left out by this analysis] the end",
            f"{'one step ' * 30}\n\nthe end",
        ),
    ],
)
def test_a_message_is_found_past_the_notes_in_it(read, written):
    turns = transcript.parse_turns(f"[Turn 1] User: {read}")

    transcript.whole_messages(turns, [(written, "")])

    assert turns[0]["text"] == written


def test_a_message_is_never_shown_shorter_than_it_can_be_read():
    """A reading is given a conversation of up to 24,000 characters whole."""
    reply = "The answer goes on. " * 1500
    turns = transcript.parse_turns(f"User: Go on.\nAssistant: {reply[:600]} {CUT}")

    transcript.whole_messages(turns, [("Go on.", reply)])

    assert turns[1]["text"] == reply.strip()


def test_a_long_conversation_is_sent_whole_as_far_as_the_drawer_takes(monkeypatch):
    monkeypatch.setattr(transcript, "WHOLE_CHARS", 50)
    monkeypatch.setattr(transcript, "CONVERSATION_CHARS", 70)
    said = [("a " * 100, "b " * 100), ("c", "")]
    text = "\n".join(
        [
            f"[Turn 1] User: {'a ' * 10}{CUT}",
            f"Assistant: {'b ' * 10}{CUT}",
            "[Turn 2] User: c",
        ]
    )

    turns = transcript.whole_messages(transcript.parse_turns(text), said)

    assert len(turns[0]["text"]) == 50 and turns[0]["text"].endswith("…")
    # No room left for it: as the model read it. A short one still fits.
    assert turns[1]["text"] == f"{'b ' * 10}{CUT}"
    assert turns[2]["text"] == "c"


def test_each_line_of_a_call_shows_its_own_words():
    """All of a recorded call is one exchange; the loaders hold the caller's
    first words as what the user wrote."""
    lines = [
        ("user", "No one called me back"),
        ("agent", "I am sorry to hear that."),
        ("user", "No"),
    ]
    names = {"user": "User", "agent": "Assistant"}
    text = "\n\n".join(
        [transcript.CALL_NOTE, *(f"{names[role]}: {said}" for role, said in lines)]
    )

    turns = transcript.whole_messages(
        transcript.parse_turns(text), [("No one called me back", "")]
    )

    assert [(m["role"], m["text"]) for m in turns] == lines


def test_a_third_person_on_a_call_speaks_for_themselves():
    """Neither the caller nor the agent: their words are nobody else's, also
    where they speak first, and a quote of them marks no reply as broken."""
    content, _said = _session_of(
        [
            ("supervisor", "This call is recorded."),
            ("user", "Where is my refund?"),
            ("agent", "Let me ask."),
            ("supervisor", "Your refund is refused."),
            ("agent", "Sorry about that."),
        ]
    )

    def broke(quote):
        turns = transcript.parse_turns(
            content, broke_turn=1, quotes=[{"quote": quote, "turn": 1}]
        )
        return [m["text"] for m in turns if m["broke"]]

    turns = [(m["role"], m["text"]) for m in transcript.parse_turns(content)]
    assert [turn for turn in turns if turn[1]] == [
        ("other", "This call is recorded."),
        ("user", "Where is my refund?"),
        ("agent", "Let me ask."),
        ("other", "Your refund is refused."),
        ("agent", "Sorry about that."),
    ]
    assert broke("Your refund is refused.") == []
    assert broke("Let me ask.") == ["Let me ask."]


def _session_of(call, *turns):
    """A session of a recorded call, its ``(role, words)``, and then ``turns``,
    as the loaders make it: ``(the text the model reads, what was written)``."""
    from ee.agenthub.insights import units
    from ee.agenthub.insights.tests import seeded_support as seed

    sent = seed.call_input([{"role": r, "message": words} for r, words in call])
    roots, _ = seed.spans(
        SID, [(sent, [], "", ""), *((ask, [], reply, "") for ask, reply in turns)]
    )
    return units._conversation(roots, {}), [units._io(root) for root in roots]


def test_a_call_the_agent_opens_reads_in_the_order_it_was_said():
    """In a session such a call starts with a line of the caller's that holds
    no words: it carries the turn's number."""
    call = [
        ("agent", "Hi, how can I help?"),
        ("user", "Move my booking."),
        ("agent", "It is moved."),
    ]
    content, said = _session_of(call, ("Thanks", "Welcome."))
    assert "[Turn 1] User: \n\nAssistant: Hi, how can I help?" in content
    assert said == [("Move my booking.", ""), ("Thanks", "Welcome.")]

    turns = transcript.whole_messages(transcript.parse_turns(content), said)

    assert [(m["role"], m["text"]) for m in turns] == [
        ("user", ""),
        *call,
        ("user", "Thanks"),
        ("agent", "Welcome."),
    ]
    assert [m["turn"] for m in turns] == [1, 1, 1, 1, 2, 2]


def test_the_callers_first_words_are_whole_where_they_were_said():
    story = "I want to move my booking. " * 200
    cut = f"{story[:400]} [4900 characters left out by this analysis] booking."
    text = f"[Turn 1] User: \n\nAssistant: Hi, how can I help?\n\nUser: {cut}"

    turns = transcript.whole_messages(transcript.parse_turns(text), [(story, "")])

    assert [m["text"] for m in turns] == ["", "Hi, how can I help?", story.strip()]


def test_a_long_calls_lines_keep_their_own_words():
    """The caller's first line can be among those left out of a long call: a
    later one that begins the same is not it."""
    call = [
        ("agent", "Hi, how can I help?"),
        ("user", "No one called me back."),
        *[("agent", "Did you get our message? " * 8), ("user", "No")] * 150,
    ]
    content, said = _session_of(call)
    read = transcript.parse_turns(content)
    assert said == [("No one called me back.", "")]
    assert "No one called me back." not in content
    assert next(m["text"] for m in read if m["text"] and m["role"] == "user") == "No"

    turns = transcript.whole_messages(transcript.parse_turns(content), said)

    assert turns == read


def test_a_line_with_no_words_is_given_no_one_elses():
    """Of a call the caller says nothing in, the loaders hold the agent's
    first words as what the user wrote."""
    text = "[Turn 1] User: \n\nAssistant: Hello?\n\n[Turn 2] User: \nAssistant: Hi."

    turns = transcript.whole_messages(
        transcript.parse_turns(text), [("Hello?", ""), ("", "Hi.")]
    )

    assert [m["text"] for m in turns] == ["", "Hello?", "", "Hi."]


def _long_session():
    """Twelve turns of about 1,500 characters each, a tool call in every one:
    ``(what the loaders give the model, what was written)``."""
    from ee.agenthub.insights.units import _Turn, _turns_text

    said = [
        (f"Question {n}.\n" + "ask " * 150, f"Answer {n}.\n" + "say " * 150)
        for n in range(1, 13)
    ]
    turns = [
        _Turn(
            f"[Turn {n}] User: {' '.join(user.split())}\n"
            f'Tool search {{"q": {n}}} -> ok\n'
            f"Assistant: {' '.join(agent.split())}"
        )
        for n, (user, agent) in enumerate(said, start=1)
    ]
    return _turns_text(turns, 9000), said


def test_a_conversation_longer_than_a_reading_shows_every_turn():
    content, said = _long_session()
    read = transcript.parse_turns(content)
    assert len({m["turn"] for m in read}) < 12
    left_out = next(n for n in range(1, 13) if n not in {m["turn"] for m in read})

    turns = transcript.whole_messages(read, said, broke_turn=left_out)

    for role, side in (("user", 0), ("agent", 1)):
        texts = [m["text"] for m in turns if m["role"] == role]
        assert texts == [pair[side].strip() for pair in said]
    assert [m["index"] for m in turns] == list(range(len(turns)))
    assert not any(m["omitted_before"] for m in turns)
    # The turns put back say their tool calls are not listed; the rest hold them.
    listed = {m["turn"] for m in turns if m["role"] == "tool"}
    unlisted = {m["turn"] for m in turns if m["steps_unlisted"]}
    assert left_out in unlisted
    assert listed | unlisted == set(range(1, 13)) and not listed & unlisted
    assert [m["turn"] for m in turns if m["broke"]] == [left_out]


def test_turns_past_what_the_drawer_takes_are_counted(monkeypatch):
    content, said = _long_session()
    read = {m["turn"] for m in transcript.parse_turns(content)}
    monkeypatch.setattr(transcript, "WHOLE_TURNS", 1)

    turns = transcript.whole_messages(transcript.parse_turns(content), said)

    shown = {m["turn"] for m in turns}
    assert shown > read and len(shown) == len(read) + 1
    assert sum(m["omitted_before"] for m in turns) == 12 - len(shown)


def test_steps_left_out_of_a_turn_are_not_turns():
    text = "\n".join(
        [
            "[Turn 1] User: hi",
            "Tool search {} -> ok",
            "[… 7 steps omitted …]",
            "Assistant: Done.",
        ]
    )
    turns = transcript.parse_turns(text)
    assert [m["omitted_before"] for m in turns] == [0, 0, 0]
    assert [m["steps_unlisted"] for m in turns] == [False, False, True]


def test_a_message_the_loaders_kept_whole_is_shown_whole():
    units = pytest.importorskip("ee.agenthub.insights.units")
    reply = "The answer goes on. " * 1000
    assert len(reply) < units.SESSION_CHARS <= transcript.TEXT_CHARS
    turns = transcript.parse_turns(f"User: Explain it.\nAssistant: {reply}")
    assert turns[1]["text"] == reply.strip()


def test_timeline_statuses():
    turns = transcript.parse_turns(SESSION_TEXT, unit="sessions", broke_turn=2)

    assert transcript.timeline(turns) == [
        {"turn": 1, "role": "user", "status": "ok"},
        {"turn": 1, "role": "agent", "status": "ok"},
        {"turn": 2, "role": "user", "status": "ok"},
        {"turn": 2, "role": "tool", "status": "error"},
        {"turn": 2, "role": "agent", "status": "broke"},
    ]


def test_ask_and_reply():
    broke = transcript.parse_turns(SESSION_TEXT, broke_turn=2)
    assert transcript.ask_and_reply(broke) == (
        "where is my refund",
        "Your refund is done.",
        2,
    )
    plain = transcript.parse_turns(SESSION_TEXT)
    assert transcript.ask_and_reply(plain) == (
        "where is my refund",
        "Your refund is done.",
        None,
    )
    assert transcript.ask_and_reply([]) == ("", "", None)


# ─── chips, buckets, links ───────────────────────────────────────────────────
def test_chips_put_system_dimensions_first_and_stop_at_the_limit():
    attrs = {
        "zeta": "z",
        "model": "gpt-5.1-mini",
        "prompt_version": "v2.4",
        "user_id": "u-1",
        "annotation.tone": "rude",
        "plan": "business",
        "empty": "",
        "nested": {"a": 1},
        "flag": True,
    }

    chips = transcript.chips_for(attrs)

    assert [c["key"] for c in chips] == [
        "prompt_version",
        "model",
        "annotation.tone",
        "flag",
        "plan",
        "zeta",
    ]
    assert chips[0] == {
        "key": "prompt_version",
        "label": "Prompt version",
        "value": "v2.4",
    }
    assert chips[2]["label"] == "Tone"
    assert chips[3]["value"] == "Yes"
    assert [c["key"] for c in transcript.chips_for(attrs, limit=2)] == [
        "prompt_version",
        "model",
    ]
    assert transcript.chips_for(None) == []


def test_whose_and_which_a_unit_is_is_no_chip():
    """A trace's reading keeps its session under ``session_id``, a session's
    under the name its spans have."""
    ids = dict.fromkeys(("user_id", "user.id", "session.id", "session_id"), "8f3a51c2")

    assert transcript.chips_for({**ids, "plan": "free"}) == [
        {"key": "plan", "label": "Plan", "value": "free"}
    ]


def test_chips_never_show_skill_file_read_evidence():
    attrs = {
        "model": "gpt-5.1-mini",
        "fi.skill.files_read.path": "/srv/skills/pdf-tools/SKILL.md",
        "fi.skill": json.dumps(
            {
                "name": "pdf-tools",
                "files_read": {"path": "/srv/skills/pdf-tools/forms.md"},
            }
        ),
        "agent.fi.skill": json.dumps(
            {"files_read": {"path": "/srv/skills/pdf-tools/SKILL.md"}}
        ),
        # A container with no evidence in it is still never a chip.
        "fi": json.dumps({"skill": {"name": "pdf-tools"}}),
        "plan": "business",
    }

    chips = transcript.chips_for(attrs)
    keys = [chip["key"] for chip in chips]

    assert "/srv/skills" not in json.dumps(chips)
    assert all("files_read" not in chip["value"] for chip in chips)
    assert "fi.skill.files_read.path" not in keys
    assert "fi" not in keys and "fi.skill" not in keys
    assert chips[0] == {"key": "model", "label": "Model", "value": "gpt-5.1-mini"}
    assert {"key": "plan", "label": "Plan", "value": "business"} in chips


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("resolved", "resolved"),
        ("partially_resolved", "partial"),
        ("escalated", "escalated"),
        ("unresolved", "unresolved"),
        ("abandoned", "unresolved"),
        ("unclear", "unclear"),
        ("", "unclear"),
        (None, "unclear"),
    ],
)
def test_outcome_buckets(outcome, expected):
    assert transcript.bucket(outcome) == expected


def test_session_links_filter_the_traces_list_to_the_session():
    at = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    now = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)

    links = transcript.links("p1", "sessions", "s-1", at, ["t-1", "t-2"], now=now)

    assert links["trace_url"] == "/dashboard/observe/p1/trace/t-2"
    url = urlsplit(links["session_url"])
    assert url.path == "/dashboard/observe/p1/llm-tracing"
    query = parse_qs(url.query)
    assert query["tab"] == ["traces"]
    assert query["selectedTab"] == ["trace"]
    assert json.loads(query["observeLinkFilter"][0]) == [
        {
            "column_id": "session_id",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "s-1",
            },
        }
    ]
    assert json.loads(query["primaryTraceDateFilter"][0]) == {
        "dateFilter": ["2026-11-30 10:00:00", "2026-12-03 10:00:00"],
        "dateOption": "Custom",
    }


def test_trace_links_open_the_trace():
    links = transcript.links("p1", "traces", "abc123", None, [])
    assert links == {
        "session_url": None,
        "trace_url": "/dashboard/observe/p1/trace/abc123",
    }
    assert transcript.links("p1", "sessions", "s-1", None, [])["trace_url"] is None


def test_session_ids_are_canonical():
    raw = "0B9C6F3A-1D2E-4F50-8A6B-7C8D9E0F1A2B"
    assert transcript.canonical_unit_id("sessions", raw) == raw.lower()
    assert transcript.canonical_unit_id("sessions", "not-a-uuid") == "not-a-uuid"
    assert transcript.canonical_unit_id("traces", raw) == raw


def test_cut_stops_at_a_word():
    assert transcript.cut("short", 10) == "short"
    cut = transcript.cut("one two three four five six seven", 15)
    assert len(cut) <= 15
    assert cut.endswith("…")
    assert cut == "one two three…"


# ─── E12 ─────────────────────────────────────────────────────────────────────
SID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


def _reading(project, unit_id, *, broke_turn=2, attrs=None):
    at = timezone.now() - timedelta(days=1)
    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=unit_id,
        user_id="",
        started_at=at,
        last_seen_at=at,
        summary="Asked where a refund is",
        lens_readings={},
        outcome="unresolved",
        sentiment=None,
        feeling="",
        failure_present=True,
        failure_mode="",
        signals={},
        no_tool=False,
        silent_failure=False,
        language="",
        quotes=[],
        broke_turn=broke_turn,
        metrics={},
        attrs=attrs or {"prompt_version": "v2.4"},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )


def _loaded(monkeypatch, texts, said=None, *, deleted=False):
    """The unit texts there are; ``said``: the messages of each as they were
    written; ``deleted``: whether a unit with none was deleted, not aged out."""
    calls = []

    def load_turns(project_id, unit, unit_ids, *, whole=False):
        calls.append((str(project_id), unit, list(unit_ids)))
        return {
            unit_id: {
                "content": texts[unit_id],
                "trace_ids": ["t-9"],
                "time": None,
                **({"said": said or []} if whole else {}),
            }
            for unit_id in unit_ids
            if unit_id in texts
        }

    monkeypatch.setattr(transcript, "load_turns", load_turns)
    monkeypatch.setattr(transcript, "was_deleted", lambda *args: deleted)
    return calls


def read(client, project, unit_id, lens="want"):
    return client.get(
        "/tracer/topics/transcript/",
        {"project_id": str(project.id), "unit_id": unit_id, "lens": lens},
    )


@pytest.mark.django_db
def test_e12_returns_the_conversation_and_its_topic(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    fact = _reading(observe_project, SID)
    TopicAssignment.objects.create(
        project=observe_project,
        lens="want",
        fact=fact,
        unit_id=SID,
        started_at=fact.started_at,
        topic=refunds,
        distance=0.1,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    calls = _loaded(monkeypatch, {SID: SESSION_TEXT})

    response = read(auth_client, observe_project, SID.upper())

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert calls == [(str(observe_project.id), "sessions", [SID])]
    assert result["unit_id"] == SID
    assert result["unit"] == "sessions"
    assert result["unit_label"] == {"one": "session", "many": "sessions"}
    assert result["outcome"] == "unresolved"
    assert result["topic"] == {
        "id": str(refunds.id),
        "name": "Refund status",
        "lens": "want",
    }
    assert result["chips"][0]["value"] == "v2.4"
    assert [t["status"] for t in result["timeline"]][-1] == "broke"
    assert result["turns"][-1]["broke"] is True
    assert result["links"]["trace_url"].endswith("/trace/t-9")


@pytest.mark.django_db
def test_e12_an_unsorted_unit_has_no_topic(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _reading(observe_project, SID)
    _loaded(monkeypatch, {SID: SESSION_TEXT})

    response = read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["topic"] is None


@pytest.mark.django_db
def test_e12_a_call_broke_at_the_reply_its_reading_quotes(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    fact = _reading(observe_project, SID, broke_turn=1)
    fact.quotes = [{"quote": "You get 90 back.", "turn": 1}]
    fact.save(update_fields=["quotes"])
    call = [
        transcript.CALL_NOTE,
        "User: Where is my refund?",
        "Assistant: You get 90 back.",
        "User: No, I paid 40.",
        "Assistant: Thank you for calling, goodbye.",
    ]
    _loaded(monkeypatch, {SID: "\n\n".join(call)})

    response = read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert [t["status"] for t in result["timeline"]] == ["ok", "broke", "ok", "ok"]
    assert [t["text"] for t in result["turns"] if t["broke"]] == ["You get 90 back."]

    # No quote holds the agent's words: no reply is said to be where it broke.
    fact.quotes = [{"quote": "No, I paid 40.", "turn": 1}]
    fact.save(update_fields=["quotes"])
    result = read(auth_client, observe_project, SID).json()["result"]
    assert [t["status"] for t in result["timeline"]] == ["ok"] * 4


@pytest.mark.django_db
def test_e12_a_unit_with_no_text_is_not_found(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _loaded(monkeypatch, {})

    response = read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert "no longer available" in response.content.decode()


@pytest.mark.django_db
def test_e12_a_reading_whose_text_is_gone_shows_what_it_recorded(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    fact = _reading(observe_project, SID)
    fact.lens_readings = {
        "want": {"answer": "Wanted to know where a refund is", "label": "Refunds"},
        "did": {"answer": "it said the refund was done", "label": "Said done"},
    }
    fact.quotes = [{"quote": "Where is my refund?", "turn": 1}, {"turn": 2}]
    fact.save(update_fields=["lens_readings", "quotes"])
    _loaded(monkeypatch, {})

    response = read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["text_missing"] is True
    assert result["turns"] == [] and result["timeline"] == []
    assert result["summary"] == "Asked where a refund is"
    assert result["outcome"] == "unresolved"
    assert result["chips"][0]["value"] == "v2.4"
    assert result["reading"] == {
        "asked": "Wanted to know where a refund is",
        "did": "it said the refund was done",
        "quotes": ["Where is my refund?"],
    }


@pytest.mark.django_db
def test_e12_a_deleted_unit_shows_nothing_its_reading_recorded(
    topics_on, auth_client, observe_project, monkeypatch
):
    """Between a delete and the removal of its reading (a cascade that is
    retried) the reading is still stored: none of it is served."""
    live(observe_project)
    fact = _reading(observe_project, SID)
    fact.quotes = [{"quote": "Where is my refund?", "turn": 1}]
    fact.save(update_fields=["quotes"])
    _loaded(monkeypatch, {}, deleted=True)

    response = read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    body = response.content.decode()
    assert "no longer available" in body
    assert "refund" not in body


@pytest.mark.django_db
def test_e12_a_unit_that_may_have_been_deleted_is_not_shown(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _reading(observe_project, SID)
    _loaded(monkeypatch, {})

    def unreachable(*args):
        raise ConnectionError("clickhouse down")

    monkeypatch.setattr(transcript, "was_deleted", unreachable)

    response = read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "transcript_unavailable"
    assert "refund" not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("unit", ["sessions", "traces"])
def test_a_unit_marked_deleted_was_deleted(observe_project, unit):
    """Its own marker in Postgres is enough: ClickHouse is not asked."""
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession

    session = TraceSession.objects.create(project=observe_project)
    trace = Trace.objects.create(project=observe_project, name="t")
    row = session if unit == "sessions" else trace
    type(row)._base_manager.filter(pk=row.pk).update(deleted=True)

    assert transcript.was_deleted(observe_project.id, unit, str(row.pk)) is True


@pytest.mark.django_db
def test_e12_a_readable_conversation_has_no_reading(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _reading(observe_project, SID)
    _loaded(monkeypatch, {SID: SESSION_TEXT})

    result = read(auth_client, observe_project, SID).json()["result"]

    assert result["text_missing"] is False
    assert result["reading"] is None


def test_load_turns_keeps_a_unit_whose_full_content_cannot_be_read(monkeypatch):
    from ee.agenthub.insights import units
    from ee.agenthub.insights.units import UnitText

    gone, empty, readable = SID, SID[:-1] + "2", SID[:-1] + "3"

    def load_sessions(project_id, session_ids, **kwargs):
        return {
            # A deduplicated root whose items are lost: no text at all.
            gone: UnitText(unit_id=gone, content_unavailable=True),
            empty: UnitText(unit_id=empty, content="  "),
            readable: UnitText(
                unit_id=readable,
                content=SESSION_TEXT,
                metrics={"source_trace_ids": ["t-1"]},
            ),
        }

    monkeypatch.setattr(units, "load_sessions", load_sessions)

    loaded = transcript.load_turns("p1", "sessions", [gone, empty, readable])

    assert loaded[gone] == {
        "content": "",
        "trace_ids": [],
        "time": None,
        "content_unavailable": True,
    }
    # A unit with no readable text at all is still left out.
    assert empty not in loaded
    assert loaded[readable]["content"] == SESSION_TEXT
    assert loaded[readable]["trace_ids"] == ["t-1"]
    assert loaded[readable]["content_unavailable"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("with_reading", [True, False])
def test_e12_a_unit_whose_full_content_cannot_be_read_says_so(
    topics_on, auth_client, observe_project, monkeypatch, with_reading
):
    live(observe_project)
    if with_reading:
        fact = _reading(observe_project, SID)
        fact.quotes = [{"quote": "Where is my refund?", "turn": 1}]
        fact.save(update_fields=["quotes"])

    marked = {"content": "", "trace_ids": [], "time": None, "content_unavailable": True}

    def load_turns(project_id, unit, unit_ids, *, whole=False):
        return {SID: marked}

    monkeypatch.setattr(transcript, "load_turns", load_turns)

    response = read(auth_client, observe_project, SID)

    # Stored but unreadable is not "no longer available": never a 404.
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["content_unavailable"] is True
    assert result["text_missing"] is True
    assert result["turns"] == [] and result["timeline"] == []
    if with_reading:
        assert result["outcome"] == "unresolved"
        assert result["reading"]["quotes"] == ["Where is my refund?"]
    else:
        assert result["outcome"] == "unclear"
        assert result["reading"] is None
        assert result["summary"] == ""


@pytest.mark.django_db
def test_e12_a_readable_conversation_is_not_marked_unavailable(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _loaded(monkeypatch, {SID: SESSION_TEXT})

    result = read(auth_client, observe_project, SID).json()["result"]

    assert result["content_unavailable"] is False
    assert result["text_missing"] is False


@pytest.mark.django_db
def test_e12_shows_the_messages_as_they_were_written(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _reading(observe_project, SID, broke_turn=1)
    text = f"[Turn 1] User: Add two numbers\nAssistant: {' '.join(CODE.split())}"
    _loaded(monkeypatch, {SID: text}, said=[("Add two numbers", CODE)])

    turns = read(auth_client, observe_project, SID).json()["result"]["turns"]

    assert [turn["text"] for turn in turns] == ["Add two numbers", CODE]
    assert turns[1]["broke"] is True


@pytest.mark.django_db
def test_load_turns_gives_what_was_written_only_when_asked(monkeypatch):
    from ee.agenthub.insights import units
    from ee.agenthub.insights.units import UnitText

    def load_sessions(project_id, session_ids, whole=False):
        said = [("Add two numbers", CODE)] if whole else []
        return {SID: UnitText(unit_id=SID, content=SESSION_TEXT, said=said)}

    monkeypatch.setattr(units, "load_sessions", load_sessions)

    assert "said" not in transcript.load_turns("p1", "sessions", [SID])[SID]
    loaded = transcript.load_turns("p1", "sessions", [SID], whole=True)
    assert loaded[SID]["said"] == [("Add two numbers", CODE)]


@pytest.mark.django_db
def test_e12_a_failed_read_is_a_retryable_error(
    topics_on, auth_client, observe_project, monkeypatch
):
    live(observe_project)

    def broken(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(transcript, "load_turns", broken)

    response = read(auth_client, observe_project, SID)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "transcript_unavailable"


@pytest.mark.django_db
def test_e12_needs_topics_live(topics_on, auth_client, observe_project, monkeypatch):
    _loaded(monkeypatch, {SID: SESSION_TEXT})
    response = read(auth_client, observe_project, SID)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"
