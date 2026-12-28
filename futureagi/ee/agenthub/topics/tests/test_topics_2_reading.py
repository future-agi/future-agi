"""Reading a unit for Topics (CONTRACT C3): basic reading without a model,
and ``read_unit`` choosing the model or basic reading. The model is stubbed;
nothing leaves the process."""

from __future__ import annotations

import pytest

from ee.agenthub.insights import llm
from ee.agenthub.insights.llm import InsightModelError, InsightModelSetupError
from ee.agenthub.insights.units import UnitText
from ee.agenthub.topics import basic, read, summarise

pytestmark = pytest.mark.unit

FAILED = (
    "[Turn 1] User: Where is my refund for order 4417?\n"
    'Tool lookup_refund {"id": "4417"} -> ERROR timeout after 30s\n'
    "Assistant: Sorry, I could not look that up.\n\n"
    "[Turn 2] User: Can I talk to a person?\n"
    "Assistant: I will open a ticket."
)
FINE = (
    "[Turn 1] User: How do I reset my password?\n"
    "Assistant: Use the link on the sign-in page."
)
LENSES = [
    "want",
    "short",
    "feel",
    "did",
    {"id": "c_goal", "question": "What was the user's goal?", "mode": "auto"},
    {
        "id": "c_plan",
        "question": "Which plan is the user on?",
        "mode": "list",
        "labels": ["Free", "Pro"],
    },
]


# ─── Basic reading ───────────────────────────────────────────────────────────
class TestBasicReading:
    def test_a_failed_step_reads_unresolved_with_its_error(self):
        reading = basic.basic_reading(FAILED, LENSES)
        assert reading["summary"] == "Where is my refund for order 4417?"
        assert reading["outcome"] == "unresolved"
        assert reading["failure_present"] is True
        assert reading["failure_mode"] == "lookup_refund: timeout after 30s"
        assert reading["lenses"] == {
            "want": {"answer": "Where is my refund for order 4417?", "label": ""},
            "short": {"answer": "lookup_refund: timeout after 30s", "label": ""},
            "feel": {"answer": "", "label": ""},
            "did": {"answer": "", "label": ""},
            "c_goal": {"answer": "Where is my refund for order 4417?", "label": ""},
            "c_plan": {"answer": "", "label": summarise.OTHER},
        }

    def test_a_failed_step_with_no_words_is_still_a_shortfall(self):
        """A blank says there was no problem, so a failure is never blank."""
        failed = "User: Hello\nTool q1 {} -> ERROR 502\nAssistant: Sorry."
        reading = basic.local_reading(failed, ["short"])
        assert reading["failure_present"] is True
        assert reading["lenses"]["short"]["answer"] == basic.FAILED_STEP
        fine = basic.local_reading(FINE, ["short"])
        assert fine["failure_present"] is False
        assert fine["lenses"]["short"]["answer"] == ""

    def test_it_guesses_nothing_else(self):
        reading = basic.basic_reading(FAILED, LENSES)
        assert reading["sentiment"] is None
        assert reading["feeling"] == ""
        assert reading["signals"] == dict.fromkeys(summarise.SIGNALS, 0)
        assert reading["no_tool"] is False
        assert reading["silent_failure"] is False
        assert reading["evidence"] == []
        assert reading["language"] == ""
        assert reading["broke_turn"] is None

    def test_it_has_every_key_a_model_reading_has(self):
        reading = basic.basic_reading(FINE, ["want"])
        model_keys = {
            "lenses",
            *summarise.SHARED_KEYS,
            "unbacked_failure",
            "signals",
            "no_tool",
            "silent_failure",
            "feeling",
            "broke_turn",
        }
        assert model_keys <= set(reading)

    def test_nothing_failed_reads_unclear(self):
        reading = basic.basic_reading(FINE, ["want", "short"])
        assert reading["outcome"] == "unclear"
        assert reading["failure_present"] is False
        assert reading["failure_mode"] == "none"
        assert reading["lenses"]["short"] == {"answer": "", "label": ""}
        assert reading["lenses"]["want"]["answer"] == "How do I reset my password?"

    def test_a_failure_written_below_its_call(self):
        text = (
            "[Turn 1] User: Send my invoice\n"
            'Tool send_invoice {"to": "me"}\n'
            "  -> ERROR mailbox full\n"
            "Assistant: Done."
        )
        assert basic.first_failure(text) == (True, "send_invoice: mailbox full")

    def test_a_step_name_with_a_space(self):
        text = '[Turn 1] User: Email me\nStep "send email" -> ERROR smtp down'
        assert basic.first_failure(text) == (True, "send email: smtp down")

    def test_a_call_that_returned_is_no_failure(self):
        text = '[Turn 1] User: Track 4417\nTool track {"id": 1}\n  -> {"ok": true}'
        assert basic.first_failure(text) == (False, "")

    def test_the_summary_is_the_first_message_cut_to_200(self):
        long = "x" * 300
        reading = basic.basic_reading(f"User: {long}\nAssistant: ok", ["want"])
        assert len(reading["summary"]) == basic.SUMMARY_CHARS
        assert reading["summary"].endswith("…")

    def test_a_unit_text_is_read_by_its_content(self):
        unit = UnitText(unit_id="s1", content=FINE)
        assert basic.basic_reading(unit, ["want"])["summary"] == (
            "How do I reset my password?"
        )

    def test_no_user_message_gives_an_empty_summary(self):
        reading = basic.basic_reading("Assistant: hello", ["want"])
        assert reading["summary"] == ""
        assert reading["lenses"]["want"]["answer"] == ""


# ─── read_unit ───────────────────────────────────────────────────────────────
READING = {
    "lenses": {"want": {"answer": "a refund", "label": "Refund"}},
    "summary": "s",
}


@pytest.fixture
def model_ok(monkeypatch):
    monkeypatch.setattr(read.llm, "check_setup", lambda: None)


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake_summarise(content, lenses, **kwargs):
        seen.append({"content": content, "lenses": lenses, **kwargs})
        return dict(READING)

    monkeypatch.setattr(read.summarise, "summarise", fake_summarise)
    return seen


def test_a_model_reading(model_ok, calls):
    unit = UnitText(unit_id="s1", content=FAILED)
    reading, mode = read.read_unit(
        unit,
        ["want"],
        agent_description="Support bot",
        redact_pii=True,
        reading_model="fast",
        spend=None,
    )
    assert mode == "model"
    assert reading == READING
    (call,) = calls
    assert call["content"] == FAILED
    assert call["lenses"] == ["want"]
    assert call["agent_description"] == "Support bot"
    assert call["redact_pii"] is True
    assert call["key"] == "s1"
    assert call["tier"] == llm.FAST and call["token_scale"] == 1.0


@pytest.mark.parametrize(
    "reading_model, tier, scale",
    [
        ("fast", llm.FAST, 1.0),
        ("balanced", llm.THINKING, 1.5),
        ("thorough", llm.THINKING, 2.0),
        ("unknown", llm.FAST, 1.0),
        (None, llm.FAST, 1.0),
    ],
)
def test_the_reading_model_picks_the_tier_and_room(
    model_ok, calls, reading_model, tier, scale
):
    read.read_unit(FINE, ["want"], reading_model=reading_model)
    assert (calls[0]["tier"], calls[0]["token_scale"]) == (tier, scale)


def test_a_setup_the_model_cant_use_reads_basic_without_calling_it(monkeypatch, calls):
    def no_setup():
        raise InsightModelSetupError("No service token", code="MODEL_SETUP")

    monkeypatch.setattr(read.llm, "check_setup", no_setup)
    reading, mode = read.read_unit(FAILED, LENSES)
    assert mode == "basic"
    assert calls == []
    assert reading == basic.basic_reading(FAILED, LENSES)


def test_a_setup_error_from_the_call_reads_basic(model_ok, monkeypatch):
    def refused(*args, **kwargs):
        raise InsightModelSetupError("The gateway refused the model", code="LICENSE")

    monkeypatch.setattr(read.summarise, "summarise", refused)
    reading, mode = read.read_unit(FAILED, ["want", "short"])
    assert mode == "basic"
    assert reading["failure_mode"] == "lookup_refund: timeout after 30s"


def test_a_failed_call_is_raised_for_the_caller_to_count(model_ok, monkeypatch):
    def failed(*args, **kwargs):
        raise InsightModelError("The model returned nothing")

    monkeypatch.setattr(read.summarise, "summarise", failed)
    with pytest.raises(InsightModelError) as raised:
        read.read_unit(FAILED, ["want"])
    assert not isinstance(raised.value, InsightModelSetupError)
