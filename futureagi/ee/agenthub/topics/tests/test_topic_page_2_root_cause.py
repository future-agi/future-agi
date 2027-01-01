"""Reading why a topic ends badly (ee.agenthub.topics.root_cause).

One thinking-model call over the numbered failing summaries. The reply is
checked before it is kept: evidence must quote, word for word (case and
spacing aside), a quote or summary given for a unit that was given; the
cause, fix and quotes are clipped; a reply with no cause stores nothing.
The kept cause is ``{text, evidence, fix, as_of}`` on Topic.root_cause.

The model call (llm.chat_json) is stubbed.
"""

from __future__ import annotations

import pytest

from ee.agenthub.insights import llm
from ee.agenthub.topics import root_cause
from tracer.models.topics import Topic
from tracer.services.topics import store

SUMMARIES = [
    {
        "unit_id": "u1",
        "outcome": "unresolved",
        "summary": "Asked where the refund is; the agent said it was done.",
        "failure_mode": "said done while pending",
        "quotes": ["Your refund is done", "The tool says pending"],
        "attrs": {"prompt_version": "v2.4"},
    },
    {
        "unit_id": "u2",
        "outcome": "escalated",
        "summary": "Asked for a human after the refund did not arrive.",
        "failure_mode": "",
        "quotes": ["I want a person"],
        "attrs": {},
    },
]


@pytest.fixture
def observe_project(db, organization, workspace):
    # tracer/tests/conftest.py's fixture does not reach this package.
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.objects.create(
        name="Root cause project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


class Model:
    def __init__(self, monkeypatch, reply):
        self.reply = reply
        self.calls = []
        monkeypatch.setattr(llm, "chat_json", self)

    def __call__(self, system, user, **kwargs):
        self.calls.append({"system": system, "user": user, **kwargs})
        return self.reply


def test_the_prompt_holds_the_numbered_summaries(monkeypatch):
    model = Model(monkeypatch, {"text": "", "evidence": [], "fix": None})
    topic = Topic(name="Refund status", description="Where a refund is")

    root_cause.write_root_cause(None, topic, SUMMARIES, spend=llm.Spend())

    [call] = model.calls
    assert call["system"] == root_cause.SYSTEM
    assert call["tier"] == llm.THINKING
    # Room for the model's thinking on top of the answer's.
    assert call["max_tokens"] == 900 + llm.THINKING_TOKENS
    assert call["temperature"] == 0.2
    lines = call["user"].split("\n")
    assert lines[0] == "Topic: Refund status"
    assert lines[1] == "About: Where a refund is"
    assert lines[2] == (
        "[1] unit u1 · unresolved · Asked where the refund is; the agent said it "
        "was done. · failure: said done while pending · prompt v2.4 · quotes: "
        '"Your refund is done" | "The tool says pending"'
    )
    assert lines[3].startswith("[2] unit u2 · escalated · Asked for a human")
    assert "failure:" not in lines[3]


def test_evidence_must_be_quoted_from_what_was_given():
    reply = {
        "text": "Refunds are marked done while the tool says pending.",
        "evidence": [
            # Case and spacing aside, copied from u1's quote.
            {"quote": "your  REFUND is done", "unit_id": "u1"},
            # Not in anything given.
            {"quote": "The refund failed silently", "unit_id": "u1"},
            # A unit that was not given.
            {"quote": "I want a person", "unit_id": "u9"},
            # From u2's own quote.
            {"quote": "I want a person", "unit_id": "u2"},
        ],
        "fix": "Check the tool reply first.",
    }

    kept = root_cause.validate(reply, SUMMARIES)

    assert kept["evidence"] == [
        {"quote": "your REFUND is done", "unit_id": "u1"},
        {"quote": "I want a person", "unit_id": "u2"},
    ]


def test_evidence_may_quote_the_summary_and_stops_at_two():
    reply = {
        "text": "Cause.",
        "evidence": [
            {"quote": "the agent said it was done", "unit_id": "u1"},
            {"quote": "Your refund is done", "unit_id": "u1"},
            {"quote": "The tool says pending", "unit_id": "u1"},
        ],
    }
    kept = root_cause.validate(reply, SUMMARIES)
    assert [e["quote"] for e in kept["evidence"]] == [
        "the agent said it was done",
        "Your refund is done",
    ]


def test_text_fix_and_quotes_are_clipped():
    long_quote = "word " * 80
    summaries = [{**SUMMARIES[0], "quotes": [long_quote]}]
    reply = {
        "text": "cause " * 100,
        "evidence": [{"quote": long_quote, "unit_id": "u1"}],
        "fix": "fix " * 100,
    }

    kept = root_cause.validate(reply, summaries)

    assert len(kept["text"]) <= root_cause.TEXT_CHARS
    assert kept["text"].endswith("…")
    assert len(kept["fix"]) <= root_cause.FIX_CHARS
    assert len(kept["evidence"][0]["quote"]) <= root_cause.QUOTE_CHARS


@pytest.mark.parametrize("fix", [None, "", "   ", 7])
def test_no_fix_is_null(fix):
    kept = root_cause.validate({"text": "Cause.", "fix": fix}, SUMMARIES)
    assert kept["fix"] is None


def test_a_crisp_question_and_its_track_names_are_kept_whole():
    question = "Did the agent say a refund was done while the tool said pending?"
    kept = root_cause.validate(
        {
            "text": "Cause.",
            "question": question,
            "track": ["said done while pending", "status reported correctly"],
        },
        SUMMARIES,
    )
    assert kept["question"] == question
    assert kept["track"] == ["said done while pending", "status reported correctly"]

    # Not a question, or too long to ask whole: none, and no names without it.
    for asked in ("The agent said done.", "Did " + "it " * 80 + "?", 7):
        kept = root_cause.validate(
            {"text": "Cause.", "question": asked, "track": ["a", "b"]}, SUMMARIES
        )
        assert "question" not in kept and "track" not in kept
    # One name only: the question stays, with no names.
    kept = root_cause.validate(
        {"text": "Cause.", "question": question, "track": ["a"]}, SUMMARIES
    )
    assert kept["question"] == question and "track" not in kept


@pytest.mark.parametrize("reply", [{"text": ""}, {"text": "   "}, {}, None, "text"])
def test_a_reply_with_no_cause_is_empty(reply):
    assert root_cause.validate(reply, SUMMARIES) == {}


@pytest.mark.django_db
def test_empty_text_stores_nothing(monkeypatch, observe_project):
    Model(monkeypatch, {"text": "", "evidence": [], "fix": "Something"})
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")

    assert (
        root_cause.write_root_cause(
            observe_project, topic, SUMMARIES, spend=llm.Spend()
        )
        == {}
    )

    topic.refresh_from_db()
    assert not topic.root_cause


def _read(project) -> list[dict]:
    """SUMMARIES, of units the project has read."""
    return [
        {
            **summary,
            "fact_id": str(
                store.upsert_fact(project, "sessions", summary["unit_id"]).pk
            ),
        }
        for summary in SUMMARIES
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("read_again", [False, True])
def test_a_unit_removed_during_the_model_call_is_no_evidence(
    monkeypatch, observe_project, read_again
):
    """Its session is deleted while the model reads: its words are neither
    saved nor answered, also when what is left of it has been read since."""
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")
    summaries = _read(observe_project)
    reply = {
        "text": "Refunds are marked done while the tool says pending.",
        "evidence": [
            {"quote": "Your refund is done", "unit_id": "u1"},
            {"quote": "I want a person", "unit_id": "u2"},
        ],
        "fix": None,
    }

    def chat_json(*args, **kwargs):
        store.tombstone_units(str(observe_project.id), ["u1"])
        if read_again:
            store.upsert_fact(observe_project, "sessions", "u1")
        return reply

    monkeypatch.setattr(llm, "chat_json", chat_json)

    out = root_cause.write_root_cause(
        observe_project, topic, summaries, spend=llm.Spend()
    )

    assert out["evidence"] == [{"quote": "I want a person", "unit_id": "u2"}]
    topic.refresh_from_db()
    assert topic.root_cause == out


@pytest.mark.django_db
def test_a_cause_read_only_from_removed_units_is_not_kept(monkeypatch, observe_project):
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")
    summaries = _read(observe_project)

    def chat_json(*args, **kwargs):
        store.tombstone_units(str(observe_project.id), ["u1", "u2"])
        return {"text": "Refunds are late.", "evidence": [], "fix": None}

    monkeypatch.setattr(llm, "chat_json", chat_json)

    assert (
        root_cause.write_root_cause(
            observe_project, topic, summaries, spend=llm.Spend()
        )
        == {}
    )
    topic.refresh_from_db()
    assert not topic.root_cause


@pytest.mark.django_db
def test_a_cause_is_kept_on_the_topic(monkeypatch, observe_project):
    Model(
        monkeypatch,
        {
            "text": "Refunds are marked done while the tool says pending.",
            "evidence": [{"quote": "Your refund is done", "unit_id": "u1"}],
            "fix": "Check the tool reply before saying a refund is done.",
        },
    )
    _read(observe_project)
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")

    out = root_cause.write_root_cause(
        observe_project, topic, SUMMARIES, spend=llm.Spend()
    )

    assert out["text"] == "Refunds are marked done while the tool says pending."
    assert out["evidence"] == [{"quote": "Your refund is done", "unit_id": "u1"}]
    assert out["fix"] == "Check the tool reply before saying a refund is done."
    assert out["as_of"]
    topic.refresh_from_db()
    assert topic.root_cause == out
