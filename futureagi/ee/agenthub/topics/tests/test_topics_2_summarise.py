"""Topics' reading additions (CONTRACT C4, §2.2.14): the map-only lens
``did``, the user's feeling and the turn where it broke, and the reading
model's tier and reply room. The model is stubbed; nothing leaves the
process."""

from __future__ import annotations

import copy

import pytest

from ee.agenthub.insights import llm, units
from ee.agenthub.insights.tests import seeded_support as seed
from ee.agenthub.topics import summarise
from tracer.services.topics import measures, transcript
from tracer.utils.bland import normalize_bland_data
from tracer.utils.eleven_labs import normalize_eleven_labs_data

pytestmark = pytest.mark.unit

CONTENT = (
    "[Turn 1] User: Where is my refund for order 4417?\n"
    'Tool lookup_refund {"id": "4417"} -> {"status": "pending"}\n'
    "Assistant: Your refund is done.\n\n"
    "[Turn 2] User: It is not in my account.\n"
    "Assistant: Let me check again."
)

REPLY = {
    "summary": "The user asked about a refund that was still pending.",
    "lenses": {
        "want": {"answer": "Know where their refund is", "label": "Refund status"},
        "did": {"answer": "looked up the refund and answered", "label": "Looked it up"},
    },
    "outcome": "unresolved",
    "sentiment": 2,
    "failure_present": False,
    "failure_basis": "none",
    "failure_mode": "none",
    "language": "English",
    "evidence": [],
    "signals": {"reasked": 1},
    "no_tool": False,
    "silent_failure": False,
    "feeling": " Frustrated ",
    "feeling_quote": "It is not in my account.",
    "broke_turn": "1",
}


def _stub(monkeypatch, reply):
    calls = []

    def fake_chat_json(system, user, **kwargs):
        calls.append({"system": system, "user": user, **kwargs})
        return copy.deepcopy(reply)

    monkeypatch.setattr(summarise, "chat_json", fake_chat_json)
    return calls


class TestMapOnlyLens:
    def test_did_resolves_like_a_built_in_lens_with_its_own_instruction(self):
        resolved = summarise.resolve_lenses(["want", "did"])
        assert [lens["id"] for lens in resolved] == ["want", "did"]
        assert resolved[1] == {
            "id": "did",
            "key": "did",
            "mode": "auto",
            "instruction": summarise.MAP_ONLY["did"],
            "question": "",
            "labels": [],
        }

    def test_did_ignores_a_question_and_does_not_shift_custom_keys(self):
        resolved = summarise.resolve_lenses(
            [
                {"id": "did", "question": "ignored"},
                {"id": "c1", "question": "Which plan?"},
            ]
        )
        assert resolved[0]["question"] == ""
        assert resolved[1]["key"] == "q1"

    def test_did_is_listed_once(self):
        assert [lens["id"] for lens in summarise.resolve_lenses(["did", "did"])] == [
            "did"
        ]

    def test_the_prompt_asks_what_the_agent_did(self):
        prompt = summarise.build_prompt(CONTENT, summarise.resolve_lenses(["did"]))
        assert (
            '"did": {"answer": "What the agent did, as its own steps, in 3-8 words'
            in prompt
        )

    def test_the_reading_carries_the_did_answer(self, monkeypatch):
        _stub(monkeypatch, REPLY)
        reading = summarise.summarise(CONTENT, ["want", "did"], key="s1")
        assert reading["lenses"]["did"] == {
            "answer": "looked up the refund and answered",
            "label": "Looked it up",
        }


class TestFeelingAndBrokeTurn:
    def test_the_prompt_asks_for_both(self):
        prompt = summarise.build_prompt(CONTENT, summarise.resolve_lenses(["want"]))
        assert '"feeling": how the user felt at the end' in prompt
        assert '"broke_turn": the [Turn N] number where it first went wrong' in prompt

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("satisfied", "satisfied"),
            (" Frustrated ", "frustrated"),
            ("CONFUSED", "confused"),
            ("neutral", "neutral"),
            ("angry", ""),
            ("", ""),
            (None, ""),
            (3, ""),
        ],
    )
    def test_feeling_is_one_of_four_or_empty(self, raw, expected):
        lenses = summarise.resolve_lenses(["want"])
        assert summarise.normalise({"feeling": raw}, lenses)["feeling"] == expected

    @pytest.mark.parametrize(
        "raw, expected",
        [
            (3, 3),
            (1, 1),
            ("2", 2),
            (" 4 ", 4),
            (2.0, 2),
            (2.5, None),
            (0, None),
            (-1, None),
            (True, None),
            ("two", None),
            (None, None),
        ],
    )
    def test_broke_turn_is_a_turn_number_or_none(self, raw, expected):
        lenses = summarise.resolve_lenses(["want"])
        assert (
            summarise.normalise({"broke_turn": raw}, lenses)["broke_turn"] == expected
        )

    def test_a_reply_without_them_reads_empty(self):
        reading = summarise.normalise({}, summarise.resolve_lenses(["want"]))
        assert reading["feeling"] == "" and reading["broke_turn"] is None

    def test_the_reading_returns_both(self, monkeypatch):
        reply = {
            **REPLY,
            "failure_present": True,
            "failure_basis": "contradicted",
            "failure_mode": "said done while pending",
            "evidence": [
                {"quote": "Your refund is done.", "supports": "failure"},
                {"quote": "It is not in my account.", "supports": "failure"},
            ],
        }
        _stub(monkeypatch, reply)
        reading = summarise.summarise(CONTENT, ["want"], key="s1")
        assert reading["feeling"] == "frustrated"
        assert reading["broke_turn"] == 1
        # Nothing broke where no failure stands.
        _stub(monkeypatch, REPLY)
        reading = summarise.summarise(CONTENT, ["want"], key="s1")
        assert reading["broke_turn"] is None

    ONCE = "[Turn 1] User: This is hopeless, fix my code.\nAssistant: Here it is."
    BACK = f"{ONCE}\n\n[Turn 2] User: Thanks, now add a test.\nAssistant: Done."
    TRACE = "User: Thanks, that fixed it.\nAssistant: Glad to hear it."

    @pytest.mark.parametrize(
        ("content", "feeling", "quote", "expected"),
        [
            # The user's words after an answer show it.
            (BACK, "satisfied", "Thanks", "satisfied"),
            (BACK, "satisfied", "User: thanks, now add a test.", "satisfied"),
            # What they came with can show trouble, never satisfaction.
            (ONCE, "frustrated", "This is hopeless", "frustrated"),
            (ONCE, "satisfied", "fix my code", "neutral"),
            ("[Turn 1] User: Thanks!", "satisfied", "Thanks", "neutral"),
            # A trace may hold the thanks for an answer that isn't in it.
            (TRACE, "satisfied", "Thanks, that fixed it", "satisfied"),
            (TRACE, "satisfied", "Glad to hear it.", "neutral"),
            (TRACE, "neutral", "", "neutral"),
            # The agent's words, words nobody wrote, or none: no feeling.
            (BACK, "satisfied", "Here it is.", "neutral"),
            (BACK, "frustrated", "I am furious", "neutral"),
            (BACK, "confused", "", "neutral"),
            (BACK, "confused", None, "neutral"),
            # Silence is one thing, whatever the reply calls it and however
            # little the user wrote.
            (ONCE, "neutral", "", "neutral"),
            (ONCE, "", "", "neutral"),
            (ONCE, "satisfied", "", "neutral"),
            (BACK, "neutral", "", "neutral"),
            (BACK, "", "", "neutral"),
            # With no words of the user there is nothing to say.
            ("[Turn 1] User: \nAssistant: Hello?", "neutral", "", ""),
            (f"[Turn 1] User: {units.IMAGE_NOTE}", "neutral", "", ""),
            # What a call reads as when its provider sends no input.
            ("User: {}\nAssistant: {}", "neutral", "", ""),
        ],
    )
    def test_a_feeling_stands_only_on_the_users_own_words(
        self, monkeypatch, content, feeling, quote, expected
    ):
        reply = copy.deepcopy(REPLY)
        reply.update(feeling=feeling, feeling_quote=quote, sentiment=1)
        reply["lenses"]["feel"] = {
            "answer": "Neutral, since the user did not react",
            "label": "No visible reaction",
        }
        _stub(monkeypatch, reply)

        reading = summarise.summarise(content, ["want", "feel"], key="s1")

        assert reading["feeling"] == expected
        # What shaped the experience only beside a feeling. The score is the
        # middle of its scale beside none, and nothing without the user's words.
        felt = expected not in ("", "neutral")
        assert bool(reading["lenses"]["feel"]["answer"]) is felt
        assert bool(reading["lenses"]["feel"]["label"]) is felt
        assert reading["sentiment"] == (1 if felt else 3 if expected else None)

    def test_the_topic_page_shows_a_call_message_by_message(self):
        made = {"request_id": "r1", "tool_name": "find", "params_as_json": "{}"}
        said = [
            {"role": "agent", "message": "Hi."},
            {"role": "user", "message": "Где мои деньги?"},
            {"role": "agent", "message": "One moment.", "tool_calls": [made]},
        ]
        turns = [(seed.call_input(said), [], "", ""), ("Thanks", [], "Bye.", "")]
        roots, _ = seed.spans("s1", turns)
        text = units._conversation(roots[:1], {}, numbered=False)
        shown = transcript.parse_turns(text, unit="traces")
        assert [(m["role"], m["text"]) for m in shown] == [
            ("agent", "Hi."),
            ("user", "Где мои деньги?"),
            ("agent", "One moment."),
            ("tool", "find {}"),
        ]
        # In a session, the whole call is the turn it came as.
        shown = transcript.parse_turns(units._conversation(roots, {}))
        assert [m["turn"] for m in shown if m["text"]] == [1] * 4 + [2] * 2

    @pytest.mark.parametrize(
        ("quotes", "broke"),
        [
            (["You get 90 back,", "No, I paid 40."], 2),
            # What shows a mistake may come first, or be the agent's own words.
            (["No, I paid 40.", "You get 90 back,"], 2),
            (["You get 90 back,", "You are right, 40."], 2),
            # A value that was redacted before the call was read.
            (["back, sent to <EMAIL_ADDRESS>."], 2),
            (["You get 90 back, sent to <EMAIL_ADD"], 2),
            # Words the agent only repeats are the caller's, and what a person
            # on the line says is no reply of the agent.
            (["my refund"], None),
            (["I can take it from here."], None),
            (["No, I paid 40."], None),
            (["<PHONE_NUMBER>", ""], None),
            ([], None),
        ],
    )
    def test_a_call_broke_at_the_reply_its_reading_quotes(self, quotes, broke):
        """All of a call is one exchange, and its last reply is most often a
        goodbye, whatever went wrong before it."""
        said = [
            {"role": "agent", "message": "Hi, how can I help?"},
            {"role": "user", "message": "Where is my refund?"},
            {"role": "agent", "message": "You get 90 back, sent to jo@example.com."},
            {"role": "user", "message": "No, I paid 40."},
            {"role": "agent", "message": "You are right, 40. That is my refund rule."},
            {"role": "supervisor", "message": "I can take it from here."},
            {"role": "agent", "message": "Thank you for calling, goodbye."},
        ]
        roots, _ = seed.spans("c1", [(seed.call_input(said), [], "", "")])
        text = units._conversation(roots, {}, numbered=False)
        turns = transcript.parse_turns(
            text,
            unit="traces",
            broke_turn=1,
            quotes=[{"quote": quote, "turn": 1} for quote in quotes],
        )
        assert [m["index"] for m in turns if m["broke"]] == (
            [] if broke is None else [broke]
        )
        assert transcript.holds_call(text)
        reply = "" if broke is None else said[broke]["message"]
        assert transcript.ask_and_reply(turns, call=True) == (
            "Where is my refund?",
            reply,
            None if broke is None else 1,
        )

    @pytest.mark.parametrize(
        "angry",
        [
            "This is the third time I call!",
            "Это уже третий раз, я очень зол!",
            "मैं बहुत नाराज़ हूँ।",
            "¡Ya es la tercera vez, qué vergüenza!",
            'You said "by Friday" and it is Monday!',
        ],
    )
    def test_the_shares_of_a_voice_project_are_of_all_its_calls(
        self, monkeypatch, angry
    ):
        """A call comes in as one trace, its transcript in the input: the
        feeling is the caller's, and the calls without one count too."""

        def text(normalized):
            sent = seed.call_input(normalized["input"]["transcript"])
            root, _ = seed.spans("c1", [(sent, [], "", "")])
            return units._conversation(root, {}, numbered=False)

        def eleven_labs(caller):
            return text(
                normalize_eleven_labs_data(
                    {
                        "conversation_id": "c1",
                        "status": "done",
                        "metadata": {},
                        "transcript": [
                            {"role": "agent", "message": "Hi, are you frustrated?"},
                            {"role": "agent", "message": None, "tool_calls": []},
                            {"role": "user", "message": caller},
                            {"role": "agent", "message": "Thanks, all fixed now."},
                        ],
                    }
                )
            )

        def bland(caller):
            rows = [
                {"user": "assistant", "text": "Hi, are you frustrated?"},
                {"user": "user", "text": caller},
                {"user": "assistant", "text": "Thanks, all fixed now."},
            ]
            return text(normalize_bland_data({"call_id": "c1", "transcripts": rows}))

        quiet = "I would like to move my booking."
        calls = [
            ("frustrated", angry, None),
            ("satisfied", "Great, that fixed it.", None),
            # The agent's words are never the caller's.
            ("frustrated", quiet, "are you frustrated?"),
            ("satisfied", quiet, "Thanks, all fixed now."),
            *[("", quiet, "")] * 6,
        ]
        for provider in (eleven_labs, bland):
            rows = []
            for feeling, caller, quote in calls:
                reply = {**REPLY, "feeling": feeling}
                reply["feeling_quote"] = caller if quote is None else quote
                _stub(monkeypatch, reply)
                read = summarise.summarise(provider(caller), ["want"], key="c1")
                rows.append({k: read[k] for k in ("feeling", "sentiment")})
            for share in ("frustrated_share", "satisfied_share"):
                assert measures.rate_counts_python(share, rows) == (1, 10)
                assert measures.reduce_python(share, rows) == 0.1
            # Two with the reply's score of 2 and eight in the middle.
            assert measures.reduce_python("sentiment_avg", rows) == 2.8

    def test_a_feeling_whose_cause_is_none_has_no_cause(self, monkeypatch):
        reply = copy.deepcopy(REPLY)
        reply["lenses"]["feel"] = {"answer": "none", "label": "None"}
        _stub(monkeypatch, reply)
        reading = summarise.summarise(CONTENT, ["feel"], key="s1")
        assert reading["feeling"] == "frustrated"
        assert reading["lenses"]["feel"] == {"answer": "", "label": ""}


class TestReadingModel:
    def test_defaults_are_the_fast_model_and_the_usual_room(self, monkeypatch):
        calls = _stub(monkeypatch, REPLY)
        summarise.summarise(CONTENT, ["want"], key="s1")
        assert calls[0]["tier"] == llm.FAST
        assert calls[0]["max_tokens"] == summarise.max_tokens_for(1)

    def test_tier_and_token_scale_reach_the_model_call(self, monkeypatch):
        calls = _stub(monkeypatch, REPLY)
        summarise.summarise(
            CONTENT, ["want", "did"], key="s1", tier=llm.THINKING, token_scale=1.5
        )
        assert calls[0]["tier"] == llm.THINKING
        assert calls[0]["max_tokens"] == int(summarise.max_tokens_for(2) * 1.5)

    def test_the_reply_room_is_at_most_twice_the_cap(self, monkeypatch):
        calls = _stub(monkeypatch, REPLY)
        summarise.summarise(CONTENT, ["want"], key="s1", token_scale=100)
        assert calls[0]["max_tokens"] == summarise.MAX_TOKENS * 2

    def test_a_bad_scale_reads_as_one(self, monkeypatch):
        calls = _stub(monkeypatch, REPLY)
        summarise.summarise(CONTENT, ["want"], key="s1", token_scale="lots")
        assert calls[0]["max_tokens"] == summarise.max_tokens_for(1)
