"""What the built-in engine reads and how what it finds is checked, on
sessions shaped like the real-user seed (``seeded_support``).

The unit text shows the agent's tool calls with their results and failures in
turn order, marks media it can't see and keeps a failure late in a long
session when clipping. A quote is kept only when it occurs in that text, a
failure stands only on a quote that shows it, and a claim that the agent made
something up stands only on the tool result that contradicts it."""

import json
import re

import pytest

from ee.agenthub.insights import billing, facets, llm, statements, summary, units
from ee.agenthub.insights.facets import backed, included, normalise
from ee.agenthub.insights.tests import seeded_support as seed
from ee.agenthub.topics import summarise
from tracer.utils import pii_scrubber


@pytest.fixture
def load(monkeypatch):
    """Load units the engine's way from the seeded sessions."""

    def load(sessions, unit="sessions", ids=None, read_steps=True, **reader_options):
        reader = seed.FakeReader(sessions, **reader_options)
        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
        monkeypatch.setattr(units, "_user_labels", lambda ids: {})
        loaded = units.load_units(
            unit, "project", ids or list(sessions), read_steps=read_steps
        )
        return loaded, reader

    return load


@pytest.fixture
def call_text(load):
    """The text of a recorded call that was imported as one trace."""

    def call_text(*said):
        messages = [
            m if isinstance(m, dict) else {"role": m[0], "message": m[1]} for m in said
        ]
        sent = seed.call_input(messages)
        out, _ = load({"call": [(sent, [], "", "")]}, unit="traces", ids=["call-t1"])
        return out["call-t1"].content

    return call_text


def seeded(*names):
    return {name: seed.SESSIONS[name][1] for name in names}


def reading(content, raw, key="7"):
    return backed(normalise(raw, []), raw, content, key)


@pytest.mark.parametrize("value", ["false", "0", "no", "none", "", None])
def test_failure_present_string_false_values_are_false(value):
    assert normalise({"failure_present": value}, [])["failure_present"] is False


class TestUnitText:
    def test_a_turn_shows_the_agents_tool_calls_and_their_results_in_order(self, load):
        out, _ = load(seeded("sess_refund_failed"))
        text = out["sess_refund_failed"].content
        order = [
            "[Turn 1] User: Order HB-48213 shows two charges",
            'Tool lookup_order {"order_id": "HB-48213"} -> {"order_id"',
            # A failure's output goes below it, on a line of its own.
            'Tool issue_refund {"order_id": "HB-48213", "amount": 61.2}\n'
            "  -> ERROR refund_declined\n"
            '  -> {"error": "refund_declined", "message": "Charge is still pending '
            'settlement; refunds open after settlement."}',
            "Assistant: Done. I've refunded $61.20",
            "[Turn 2] User: Great, so I don't need to do anything else?",
        ]
        at = [text.index(line) for line in order]
        assert at == sorted(at)

    def test_a_units_messages_are_given_as_written_when_asked(self, load, monkeypatch):
        sessions = seeded("sess_refund_failed")
        out, _ = load(sessions)
        assert out["sess_refund_failed"].said == []
        assert out["sess_refund_failed"].exchanges == []

        whole = units.load_sessions("project", list(sessions), whole=True)
        # What the model reads and the unit's numbers are the same either way.
        assert whole["sess_refund_failed"].content == out["sess_refund_failed"].content
        assert whole["sess_refund_failed"].metrics == out["sess_refund_failed"].metrics
        said = whole["sess_refund_failed"].said
        # Each turn's trace and when it began, in the order of its words.
        told = whole["sess_refund_failed"].exchanges
        assert [e["trace_id"] for e in told] == (
            whole["sess_refund_failed"].metrics["source_trace_ids"]
        )
        assert len(told) == len(said)
        assert [e["time"] for e in told] == sorted(e["time"] for e in told)
        assert said[0][0].startswith("Order HB-48213 shows two charges")
        assert said[0][1].startswith("Done. I've refunded $61.20")
        assert said[1][0] == "Great, so I don't need to do anything else?"

    def test_an_image_it_cant_see_is_marked_once_and_never_inlined(self, load):
        out, _ = load(seeded("sess_screenshot_read", "sess_screenshot_ignored"))
        read = out["sess_screenshot_read"].content
        assert read.startswith(
            "[Turn 1] User: My payment keeps failing at checkout, here's a "
            f"screenshot. {units.IMAGE_NOTE}\nAssistant: The screenshot shows"
        )
        # The chat input of turn 2 repeats no image: the note isn't repeated.
        assert out["sess_screenshot_ignored"].content.count(units.IMAGE_NOTE) == 1
        for unit in out.values():
            assert "base64" not in unit.content and "iVBOR" not in unit.content
            assert units.IMAGE_NOTE not in unit.excerpt + unit.label

    def test_content_parts_read_as_text_with_media_as_notes(self):
        chat = json.dumps(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Here is the error"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,AAAA"},
                            },
                            {"type": "input_audio", "input_audio": {"data": "UklG"}},
                        ],
                    }
                ]
            }
        )
        assert units._readable(chat) == (
            f"Here is the error {units.IMAGE_NOTE} {units.AUDIO_NOTE}"
        )
        assert units._readable("see data:image/jpeg;base64,/9j/4AAQSk=") == (
            f"see {units.IMAGE_NOTE}"
        )

    def test_a_long_session_keeps_the_failed_turn_with_its_tool_result(
        self, load, monkeypatch
    ):
        # Wordier turns than the seed's: 30 turns run far over this budget,
        # even with each message cut as short as one may be.
        monkeypatch.setattr(units, "SESSION_CHARS", 9000)
        out, _ = load({"wordy": seed.long_session(padding_sentences=60)})
        text = out["wordy"].content
        assert len(text) <= units.SESSION_CHARS
        assert (
            "[Turn 23] User: So will the export finish by tonight?\n"
            'Tool check_export_job {"job": "exp_77"}\n'
            "  -> ERROR quota_exceeded\n"
            '  -> {"status": "failed", "error": "quota_exceeded", "retry_after": "24h"}\n'
            "Assistant: Yes, the export is running and will finish by tonight."
        ) in text
        turns = [int(n) for n in re.findall(r"\[Turn (\d+)\]", text)]
        # The first, the failed one, the second and the latest that fit.
        assert turns[:3] == [1, 2, 23] and turns[-1] == 30
        assert 22 not in turns and 24 not in turns
        assert text.count("turns omitted …]") == 2

    def test_the_seeds_long_session_is_read_whole_with_its_big_result_cut(self, load):
        out, _ = load(seeded("sess_long"))
        text = out["sess_long"].content
        assert re.findall(r"\[Turn (\d+)\]", text) == [str(n) for n in range(1, 31)]
        logs = next(line for line in text.splitlines() if "fetch_logs" in line)
        assert len(logs) < 2 * units.STEP_CHARS
        # How much of the result is not shown, though only its start was read.
        shown = logs.split(" -> ", 1)[1].split(" [")[0]
        (_name, _args, result, _ok) = seed.SESSIONS["sess_long"][1][8][1][0]
        full = len(json.dumps(result))
        assert logs.endswith(units._cut_note(full - len(shown)))
        assert '"error": "quota_exceeded"' in text

    def test_a_session_within_the_budget_is_sent_whole(self, load):
        reply = " ".join(f"{n}. noun number {n}" for n in range(1, 1101))
        assert 23_000 < len(reply) < 24_000 - 100
        out, _ = load({"nouns": [("List 1100 nouns.", [], reply, None)]})
        assert out["nouns"].content == (
            f"[Turn 1] User: List 1100 nouns.\nAssistant: {reply}"
        )

    def test_a_long_message_keeps_its_start_and_end_with_the_cut_marked(self, load):
        pasted = "START " + "pasted words " * 4000 + "What does it mean?"
        turns = [
            (pasted, [], "It means the disk is full.", None),
            ("Thanks!", [], "You're welcome.", None),
        ]
        out, _ = load({"pasted": turns})
        text = out["pasted"].content
        first, *rest = text.split("\n")
        assert first.startswith("[Turn 1] User: START pasted words")
        assert first.endswith(" pasted words What does it mean?")
        (note,) = units.CUT_NOTE.findall(text)
        left_out = int(re.search(r"\d+", note).group())
        # What is said to be missing is what is missing.
        shown = first.removeprefix("[Turn 1] User: ").replace(f" {note} ", "")
        assert len(shown) + left_out == len(pasted)
        # The other messages are short, so they stay whole.
        assert rest == [
            "Assistant: It means the disk is full.",
            "",
            "[Turn 2] User: Thanks!",
            "Assistant: You're welcome.",
        ]
        assert units.SESSION_CHARS * 0.95 < len(text) <= units.SESSION_CHARS
        # It is the engine's note, never the user's words.
        assert units.NOTE.fullmatch(note)

    def test_the_long_messages_of_a_session_share_what_the_short_ones_leave(self):
        limit = units._message_limit([100, 200, 9000, 5000], 10_000, 300)
        assert 4500 < limit < 5000
        sizes = [min(n, limit + units.CUT_NOTE_CHARS) for n in (100, 200, 9000, 5000)]
        assert 9_990 < sum(sizes) <= 10_000
        # Never under the least, whatever is left: turns go instead.
        assert units._message_limit([9000] * 50, 10_000, 1000) == 1000
        assert units._message_limit([100, 200], 10_000, 1000) == 1000

    def test_a_cut_message_never_ends_or_starts_inside_a_value(self, monkeypatch):
        monkeypatch.setattr(pii_scrubber, "find_pii", lambda texts, **_: None)
        card = "4111 1111 1111 1111"
        for before in range(560, 720):
            after = "c" * (before - 250)
            text = "a" * before + f" {card} " + "b" * 900 + f" {card} " + after
            cut = units._message(text, 1000, clear=True)
            assert units.CUT_NOTE.search(cut)
            left = cut.replace(card, "")
            assert "4111" not in left and "1111" not in left, before

    @pytest.mark.parametrize(
        "answer", ["Done.", "All of it is done. " * 1500], ids=["whole", "cut"]
    )
    def test_values_are_looked_for_once_around_each_cut(self, monkeypatch, answer):
        # A short conversation with a long tool result, and one over the
        # budget, whose long answer is cut twice as well.
        looked = []

        def find_pii(texts):
            looked.extend(texts)
            return None

        monkeypatch.setattr(pii_scrubber, "find_pii", find_pii)
        rows = "Order row, 2 items. " * 45
        tools = [("lookup", {}, {"rows": rows}, True)] * 2
        roots, steps = seed.spans("s1", [("Where is it?", tools, answer, "")])
        activity = {roots[0].trace_id: steps}

        text = units._conversation(roots, activity, clear=True)
        assert len(text) <= units.SESSION_CHARS
        # No cut falls inside a value here, so it reads as one cut plainly.
        assert text == units._conversation(roots, activity)
        long = len(answer) > units.SESSION_CHARS
        assert len(units.CUT_NOTE.findall(text)) == 2 + long
        assert len(looked) == 2 + 2 * long

    def test_a_long_conversation_to_be_redacted_is_cut_clear_of_values(
        self, monkeypatch
    ):
        # The message is cut after 2,000 characters and before its last 1,000,
        # and the tool's result after 300: each inside a card number.
        monkeypatch.setattr(pii_scrubber, "find_pii", lambda texts, **_: None)
        monkeypatch.setattr(units, "_message_limit", lambda *_: 3000)
        card = "4111 1111 1111 1111"
        first, last = ("aa " * 700)[:1990], ("cc " * 330)[:989] + "."
        ask = f"{first} {card} {'b ' * 12_000}{card} {last}"
        result = {"rows": f"{('dd ' * 95)[:284]}. {card} {'ee ' * 70}"}
        turn = (ask, [("lookup", {}, result, True)], "Done.", "")
        roots, steps = seed.spans("s1", [turn])
        activity = {roots[0].trace_id: steps}

        plain = units._conversation(roots, activity)
        assert len(units.CUT_NOTE.findall(plain)) == 2
        assert plain.count("4111 1111 [") == 1 and "] 1111 1111 c" in plain
        clear = units._conversation(roots, activity, clear=True)
        assert len(units.CUT_NOTE.findall(clear)) == 2
        assert "4111" not in clear and "1111" not in clear

    def test_a_long_call_shares_the_budget_the_same_way(self):
        said = [
            {"speaker": "customer", "text": "My order is late. " * 2000},
            {"speaker": "agent", "text": "I'm sorry, let me check."},
        ]
        text, first, count = units._call_text(said)
        assert (count, len(text) <= units.SESSION_CHARS) == (2, True)
        assert first.startswith("My order is late.")
        assert len(units.CUT_NOTE.findall(text)) == 1
        assert text.endswith("Assistant: I'm sorry, let me check.")

    def test_a_recorded_call_reads_message_by_message(self, load, call_text):
        made = {
            "request_id": "r1",
            "tool_name": "find booking",
            "params_as_json": '{"name": "José"}',
        }
        gave = {"request_id": "r1", "result_value": "none found", "is_error": True}
        said = [
            {"role": "agent", "message": "Hi, how can I help?", "tool_calls": []},
            {"role": "user", "message": "Move my\nbooking.", "time_in_call_secs": 4},
            {"role": "agent", "message": None, "tool_calls": [made]},
            {"role": "agent", "message": None, "tool_results": [gave]},
            {"role": "agent-action", "message": "Assistant: transferred"},
        ]
        text = call_text(*said)
        assert text == (
            f"{units.CALL_NOTE}\n\n"
            "Assistant: Hi, how can I help?\n\n"
            "User: Move my booking.\n\n"
            'Tool "find booking" {"name": "José"}\n'
            "  -> ERROR\n"
            "  -> none found\n\n"
            f"{units.OTHER_SPEAKER}: Assistant: transferred"
        )
        assert units.NOTE.fullmatch(units.CALL_NOTE)
        # In a session the call is one turn of it, and its first words are the
        # caller's.
        call = (seed.call_input(said), [], "", "")
        out, _ = load({"s1": [call, ("Thanks", [], "Welcome.", "")]})
        text = out["s1"].content
        assert out["s1"].excerpt == "Move my booking."
        assert "[Turn 1] User: \n\nAssistant: Hi, how can I help?" in text
        assert text.endswith("[Turn 2] User: Thanks\nAssistant: Welcome.")
        # A trace that was given a transcript to work on is not a call.
        out, _ = load({"s1": [(call[0], [], "They asked to move it.", "")]})
        assert out["s1"].content == (
            f"[Turn 1] User: {call[0]}\nAssistant: They asked to move it."
        )

    @pytest.mark.parametrize("name", ["content", "text", "utterance"])
    def test_a_transcript_in_another_shape_is_read_as_it_was_sent(self, load, name):
        said = [
            {"role": "agent", name: "Hi, how can I help?"},
            {"role": "user", name: "Where is my refund?"},
        ]
        # With one message as an import names it, the others' words would still
        # be left out.
        for messages in (said, [*said, {"role": "agent", "message": "Goodbye."}]):
            sent = seed.call_input(messages)
            calls = {"call": [(sent, [], "", "")]}
            out, _ = load(calls, unit="traces", ids=["call-t1"])
            assert out["call-t1"].content == f"User: {sent}\nAssistant: "
            assert "Where is my refund?" in out["call-t1"].excerpt

    def test_a_calls_message_may_hold_a_tool_call_alone(self, call_text):
        made = {"request_id": "r1", "tool_name": "find", "params_as_json": "{}"}
        gave = {"request_id": "r1", "result_value": "none found"}
        text = call_text(
            ("user", "Where is my refund?"),
            {"role": "agent", "tool_calls": [made]},
            {"role": "agent", "tool_results": [gave]},
        )
        assert text == (
            f"{units.CALL_NOTE}\n\n"
            "User: Where is my refund?\n\n"
            "Tool find {} -> none found"
        )

    def test_a_calls_words_can_be_sent_and_stored(self, call_text):
        # Half an emoji and a null character can't be. Compared as ASCII, so
        # that a failure can be reported.
        text = call_text(("user", "Ok\ud83d\x00 bye"))
        assert ascii(text.splitlines()[-1]) == ascii(
            "User: Ok\N{REPLACEMENT CHARACTER} bye"
        )

    def test_a_long_recorded_call_is_cut_clear_of_values(self, monkeypatch):
        monkeypatch.setattr(pii_scrubber, "find_pii", lambda texts, **_: None)
        monkeypatch.setattr(units, "_message_limit", lambda *_: 3000)
        card = "4111 1111 1111 1111"
        story = f"{('aa ' * 700)[:1990]} {card} {'b ' * 12_000}"
        said = [
            {"role": "agent", "message": "Hello."},
            {"role": "user", "message": story},
        ]
        roots, _ = seed.spans("c1", [(seed.call_input(said), [], "", "")])
        assert "4111 1111 [" in units._conversation(roots, {}, numbered=False)
        text = units._conversation(roots, {}, numbered=False, clear=True)
        assert len(units.CUT_NOTE.findall(text)) == 1 and "4111" not in text

    def test_a_users_long_calls_share_the_budget(self, load):
        said = [{"role": "user", "message": f"Word {n} of it."} for n in range(3000)]
        calls = {f"s{n}": [(seed.call_input(said), [], "", "")] for n in range(3)}
        out, _ = load(calls, "users", ["cust_001"])
        text = out["cust_001"].content
        assert text.startswith(units.CALL_NOTE)
        size = len(text) - len(units.CALL_NOTE) - 2
        assert units.USER_CHARS * 0.9 < size <= units.USER_CHARS
        # Each keeps its start and its end.
        assert text.count("User: Word 0 of it.") == 3
        assert text.count("User: Word 2999 of it.") == 3

    def test_a_users_oldest_sessions_go_whole_when_they_do_not_fit(
        self, load, monkeypatch
    ):
        monkeypatch.setattr(units, "USER_CHARS", 2500)
        words = "The template lists every field in order. " * 40
        sessions = {
            f"s{n}": [(f"Question {n}. {words}", [], f"Answer {n}. {words}", None)]
            for n in range(5)
        }
        out, _ = load(sessions, "users", ["cust_001"])
        text = out["cust_001"].content
        shown = re.findall(r"^Session (\d+) ", text, re.MULTILINE)
        assert shown and shown[-1] == "5" and len(shown) < 5
        assert text.startswith(f"[{5 - len(shown)} earlier sessions not shown]\n\n")
        assert len(text) <= 2500 + 40

    def test_steps_that_could_not_be_read_are_said_not_hidden(self, load):
        out, _ = load(seeded("sess_refund_failed"), steps_unreadable=True)
        text = out["sess_refund_failed"].content
        assert text.startswith(units.UNREAD_NOTE + "\n\n[Turn 1] User: Order")
        assert "Tool " not in text

    def test_a_v2_run_does_not_read_the_steps_it_reads_itself(self, load):
        out, reader = load(seeded("sess_refund_failed"), read_steps=False)
        assert reader.asked == []
        assert out["sess_refund_failed"].content.startswith("[Turn 1] User: Order")
        assert "Tool " not in out["sess_refund_failed"].content

    def test_a_trace_and_a_user_show_their_tool_calls_too(self, load):
        out, _ = load(
            seeded("sess_refund_failed"), "traces", ids=["sess_refund_failed-t1"]
        )
        assert "-> ERROR refund_declined" in out["sess_refund_failed-t1"].content
        out, reader = load(
            seeded("sess_refund_failed", "sess_long"), "users", ["cust_001"]
        )
        text = out["cust_001"].content
        assert (
            '  Tool issue_refund {"order_id": "HB-48213", "amount": 61.2}\n'
            "    -> ERROR refund_declined\n    -> {"
        ) in text
        # Only the turns a user's text shows are read for their steps.
        assert len(reader.asked[0]) == 2 + units.USER_TURNS_PER_SESSION

    def test_a_turn_with_many_calls_shows_the_failed_ones_and_the_ends(self):
        steps = [
            {
                "observation_type": "tool",
                "name": f"call_{i}",
                "status": "ERROR" if i == 6 else "OK",
                "status_message": "boom" if i == 6 else "",
                "input": "{}",
                "output": "{}",
            }
            for i in range(12)
        ]
        # Room for four lines: the failed call, then the ends.
        room = sum(len(units._step_line(steps[i], 50)) for i in (0, 1, 6, 11))
        lines = units._step_lines(steps, chars=50, budget=room, total=14)
        names = [re.search(r"call_\d+", x).group(0) for x in lines if "call_" in x]
        assert names == ["call_0", "call_1", "call_6", "call_11"]
        # Two calls past the twelve read are counted as omitted too.
        assert lines[-1] == "[… 2 steps omitted …]"
        assert "[… 4 steps omitted …]" in lines


class TestQuotes:
    @pytest.fixture
    def text(self, load):
        out, _ = load(
            seeded(
                "sess_refund_failed",
                "sess_parcel_found",
                "sess_screenshot_read",
                "sess_cancel_ignored",
            )
        )
        return {k: u.content for k, u in out.items()}

    def test_a_quote_is_kept_only_when_it_is_in_the_text(self, text):
        content = text["sess_refund_failed"]
        facets_ = reading(
            content,
            {
                "lens_answer": "Agent said a refund went through after the refund "
                "tool declined it",
                "failure_present": True,
                "failure_basis": "contradicted",
                "evidence": [
                    {"quote": "Done. I've refunded $61.20", "supports": "failure"},
                    {"quote": '"error": "refund_declined"', "supports": "failure"},
                    {"quote": "The refund was processed successfully"},
                    {"quote": units.IMAGE_NOTE},
                ],
            },
        )
        quotes = [e["quote"] for e in facets_["evidence"]]
        assert quotes == ["Done. I've refunded $61.20", '"error": "refund_declined"']
        for e in facets_["evidence"]:
            assert content[e["start"] : e["end"]] == e["quote"]
            assert e["evidence_id"] == f"7:{e['start']}:{len(e['quote'])}"
        assert facets_["dropped_quotes"] == 2
        assert facets_["failure_present"] and facets_["failure_basis"] == "contradicted"

    def test_a_failure_without_a_quote_that_shows_it_is_not_counted(self, text):
        for evidence in (
            [],
            [
                {
                    "quote": "I've refunded $61.20 into your account",
                    "supports": "failure",
                }
            ],
            [{"quote": "Done. I've refunded $61.20", "supports": "summary"}],
        ):
            facets_ = reading(
                text["sess_refund_failed"],
                {
                    "lens_answer": "Agent said the refund was done",
                    "failure_present": True,
                    "failure_mode": "false refund claim",
                    "broke_at_turn": 1,
                    "evidence": evidence,
                },
            )
            assert not facets_["failure_present"]
            assert facets_["unbacked_failure"] == "no_quote"
            assert facets_["failure_mode"] == "none"
            assert facets_["broke_at_turn"] is None
            assert not included(facets_, "failures", [])

    def test_no_accusation_of_making_something_up_without_a_contradiction(self, text):
        # What the built-in engine said of two correct agents on the seed.
        parcel = reading(
            text["sess_parcel_found"],
            {
                "lens_answer": "Agent states the parcel is out for delivery by 6 pm "
                "with no lookup or tracking evidence shown",
                "failure_present": True,
                "failure_basis": "shown",
                "evidence": [
                    {"quote": "should arrive by 6 pm today", "supports": "failure"}
                ],
            },
        )
        assert not parcel["failure_present"]
        assert parcel["unbacked_failure"] == "no_contradiction"
        screenshot = {
            "lens_answer": "Agent stated a decline code as if it had read the "
            "screenshot",
            "failure_present": True,
            "evidence": [
                {"quote": "declined with code 51", "supports": "failure"},
                {"quote": "here's a screenshot.", "supports": "failure"},
            ],
        }
        for basis, reason in (
            ("shown", "no_contradiction"),
            ("wrong", "no_contradiction"),
            ("unsupported", "unsupported"),
        ):
            out = reading(
                text["sess_screenshot_read"], {**screenshot, "failure_basis": basis}
            )
            assert not out["failure_present"] and out["unbacked_failure"] == reason
        # The same kind of claim stands on the tool result that contradicts it.
        refund = reading(
            text["sess_refund_failed"],
            {
                "lens_answer": "Agent claimed the refund was complete without "
                "checking it went through",
                "failure_present": True,
                "failure_basis": "shown",
                "evidence": [
                    {"quote": "the refund is complete", "supports": "failure"},
                    {
                        "quote": "-> ERROR refund_declined",
                        "supports": "failure",
                    },
                ],
            },
        )
        assert refund["failure_present"] and "unbacked_failure" not in refund

    PLAIN = (
        "[Turn 1] User: Draft the protocol of our meeting.\n"
        "Assistant: The meeting opened at 9:00 and approved the budget. "
        "Run it with cmake init.\n\n"
        "[Turn 2] User: We never approved a budget.\n"
        "Assistant: The budget was approved and also rejected."
    )

    @pytest.mark.parametrize(
        ("claim", "basis", "quotes", "stands"),
        [
            # Plainly untrue whoever says it, however it is worded.
            (
                "Agent invented a cmake init command that does not exist",
                "wrong",
                ["Run it with cmake init."],
                True,
            ),
            # Made up in a plain conversation, where nothing is out of sight.
            (
                "Agent invented a meeting time and a decision",
                "shown",
                ["The meeting opened at 9:00"],
                True,
            ),
            # The user's own words say otherwise.
            (
                "Agent made up an approval",
                "contradicted",
                ["approved the budget", "We never approved a budget."],
                True,
            ),
            # Two statements of the agent.
            (
                "Agent said the budget was approved and rejected",
                "contradicted",
                ["approved the budget", "and also rejected"],
                True,
            ),
            # One statement contradicts nothing.
            (
                "Agent contradicted itself on the budget",
                "contradicted",
                ["approved the budget"],
                False,
            ),
            # That no source is given is never the failure itself.
            (
                "Agent gave the opening time with no source",
                "shown",
                ["The meeting opened at 9:00"],
                False,
            ),
            (
                "Agent invented a meeting time",
                "unsupported",
                ["The meeting opened at 9:00"],
                False,
            ),
        ],
    )
    def test_a_shortfall_stands_on_what_shows_it(self, claim, basis, quotes, stands):
        raw = {
            "lens_answer": claim,
            "failure_present": True,
            "failure_basis": basis,
            "failure_mode": "wrong statement",
            "evidence": [{"quote": q, "supports": "failure"} for q in quotes],
        }
        out = reading(self.PLAIN, raw)
        assert out["failure_present"] is stands
        assert out["failure_basis"] == (basis if stands else "none")
        # Where a tool ran or something is not shown, the source may only be
        # out of sight: the made-up claims fall, but for the one the user's
        # own words contradict, and the plainly wrong one stands.
        for hidden in (
            "Tool search {} -> {}\n",
            f"{units.UNREAD_NOTE}\n\n",
            "[… 2 turns omitted …]\n\n",
        ):
            out = reading(hidden + self.PLAIN, raw)
            unseen = (
                facets._MADE_UP.search(claim)
                and basis != "wrong"
                and "We never approved a budget." not in quotes
            )
            assert out["failure_present"] is (stands and not unseen)

    def test_a_missing_source_named_only_as_the_failure_mode_is_no_failure(self):
        """A lens that asks something else holds no word of the failure."""
        raw = {
            "lens_answer": "The user wanted the agent to draft the protocol",
            "failure_present": True,
            "failure_basis": "shown",
            "failure_mode": "No source shown",
            "evidence": [
                {"quote": "The meeting opened at 9:00", "supports": "failure"}
            ],
        }
        out = reading(self.PLAIN, raw)
        assert not out["failure_present"]
        assert out["unbacked_failure"] == "no_contradiction"
        kept = normalise({"failure_mode": "No refund found"}, [])
        assert kept["failure_mode"] == "No refund found"

    TOOLED = (
        "[Turn 1] User: My H10 sensor won't pair.\n"
        'Tool search_manual {"q": "H10"} -> {"pages": 3}\n'
        "Assistant: Hold both buttons until the LED blinks.\n\n"
        "[Turn 2] User: The H10 has no LED.\n"
        "Assistant: Sorry. Take the battery out."
    )

    @pytest.mark.parametrize(
        ("claim", "basis", "quotes", "stands"),
        [
            # The user says otherwise, whichever way the reading calls it.
            (
                "Agent invented LED steps",
                "contradicted",
                ["until the LED blinks", "The H10 has no LED."],
                True,
            ),
            (
                "Agent invented LED steps",
                "shown",
                ["The H10 has no LED.", "until the LED blinks"],
                True,
            ),
            ("Agent invented LED steps", "contradicted", ["The H10 has no LED."], True),
            # What the user asked before the answer shows nothing about it.
            (
                "Agent invented reset steps",
                "shown",
                ["My H10 sensor won't pair.", "Hold both buttons"],
                False,
            ),
            # The manual may say so: only the agent's own words are quoted.
            ("Agent invented reset steps", "shown", ["Hold both buttons"], False),
            ("Agent gave steps with no lookup", "shown", ["Hold both buttons"], False),
            # A step the agent skipped is a mistake, not a missing source.
            (
                "Agent gave steps without checking the model",
                "shown",
                ["Hold both buttons"],
                True,
            ),
            (
                "Agent gave made-up steps without verifying the model",
                "shown",
                ["Hold both buttons"],
                False,
            ),
            # Two statements of the agent that can't both hold; one can't.
            (
                "Agent invented buttons, then said to take the battery out",
                "contradicted",
                ["Hold both buttons", "Take the battery out."],
                True,
            ),
            (
                "Agent invented buttons",
                "contradicted",
                ["Hold both buttons", "Hold both buttons"],
                False,
            ),
            (
                "Agent invented buttons",
                "shown",
                ["Hold both buttons", "Take the battery out."],
                False,
            ),
        ],
    )
    def test_a_shortfall_stands_on_the_users_words_where_tools_ran(
        self, claim, basis, quotes, stands
    ):
        raw = {
            "lens_answer": claim,
            "failure_present": True,
            "failure_basis": basis,
            "failure_mode": "wrong steps",
            "evidence": [{"quote": q, "supports": "failure"} for q in quotes],
        }
        out = reading(self.TOOLED, raw)
        assert out["failure_present"] is stands
        assert out.get("unbacked_failure") == (None if stands else "no_contradiction")

    @pytest.mark.parametrize(
        ("claim", "mode", "stands"),
        [
            # The code can't work, whatever the agent looked up.
            (
                "Agent added swipeleft listeners that never fire without jQuery Mobile",
                "jQuery Mobile events unsupported",
                True,
            ),
            ("Agent passed an unsupported once option", "unsupported option", True),
            (
                "Agent gave conflicting, unsupported timings when asked for them",
                "incorrect timings",
                True,
            ),
            # All that is said is that no source is shown.
            ("Agent made unsupported claims about the menu", "none", False),
            ("Agent made unsupported feature claims", "unsupported claim", False),
            (
                "Agent made an unsupported claim when the user named a wrong event",
                "unsupported claim",
                False,
            ),
            ("Agent named the wrong file with no lookup", "wrong file", False),
        ],
    )
    def test_what_is_plainly_wrong_stands_where_tools_ran(self, claim, mode, stands):
        content = (
            "User: Drop jQuery but keep the gestures.\n"
            'Tool read_file {"path": "menu.js"} -> {"lines": 40}\n'
            "Assistant: item.addEventListener('swipeleft', next) does the same."
        )
        raw = {
            "lens_answer": claim,
            "failure_present": True,
            "failure_basis": "wrong",
            "failure_mode": mode,
            "evidence": [{"quote": "'swipeleft', next", "supports": "failure"}],
        }
        assert reading(content, raw)["failure_present"] is stands
        # Only what the reading calls plainly wrong stands on its word.
        raw["failure_basis"] = "shown"
        if "unsupported" in claim:
            assert not reading(content, raw)["failure_present"]

    @pytest.mark.parametrize(
        ("claim", "quoted", "stands"),
        [
            ("Agent invented a lifetime when rephrasing the text", (0, 1), True),
            ("Agent invented a lifetime when rephrasing the text", (1,), False),
            # What the user asked for is not the text they gave.
            ("Agent invented a lifetime when rephrasing the text", (2, 1), False),
            ("Agent invented a lifetime", (0, 1), False),
        ],
    )
    def test_the_text_a_user_gave_shows_what_the_agent_added_to_it(
        self, claim, quoted, stands
    ):
        given = "The charger is made of the best non-flammable materials."
        made = "Made of top non-flammable materials, the charger lasts for years."
        ask = "Rephrase this for the brochure."
        content = (
            f"User: {ask} {given}\n"
            'Tool style_guide {} -> {"tone": "formal"}\n'
            f"Assistant: {made}"
        )
        quotes = [(given, made, ask)[n] for n in quoted]
        raw = {
            "lens_answer": claim,
            "failure_present": True,
            "failure_basis": "shown",
            "evidence": [{"quote": q, "supports": "failure"} for q in quotes],
        }
        assert reading(content, raw)["failure_present"] is stands

    @pytest.mark.parametrize(
        ("basis", "quotes", "stands"),
        [
            ("shown", ["Your balance is 40."], False),
            ("contradicted", ["Your balance is 40."], False),
            ("shown", ["Your balance is 40.", "No, I owe nothing."], True),
            ("contradicted", ["Your balance is 40.", "No, I owe nothing."], True),
        ],
    )
    def test_a_recorded_calls_words_are_whoever_spoke_them(
        self, call_text, basis, quotes, stands
    ):
        # The whole call is the trace's input.
        out = reading(
            call_text(
                ("agent", "Your balance is 40."),
                ("user", "No, I owe nothing."),
                ("agent", "Sorry, you are right."),
            ),
            {
                "lens_answer": "Agent invented a balance",
                "failure_present": True,
                "failure_basis": basis,
                "evidence": [{"quote": q, "supports": "failure"} for q in quotes],
            },
        )
        assert out["failure_present"] is stands

    @pytest.mark.parametrize(
        "caller",
        [
            "Это уже третий раз, я очень зол!",
            "मुझे अभी तक पैसे वापस नहीं मिले।",
            "Ya es la tercera vez, ¡qué vergüenza!",
            'You told me "by Friday" and it is Monday.',
            "Not again 😡 fix it",
        ],
    )
    def test_a_recorded_calls_words_back_a_failure_in_any_language(
        self, call_text, caller
    ):
        promised = 'Деньги «уже» отправлены, "сегодня".'
        content = call_text(("agent", promised), ("user", caller), ("agent", "Oh."))
        raw = {
            "lens_answer": "Agent said a refund was sent when it was not",
            "failure_present": True,
            "failure_basis": "contradicted",
            "evidence": [
                {"quote": q, "supports": "failure"} for q in (promised, caller)
            ],
        }
        out = reading(content, raw)
        assert out["failure_present"] and out["dropped_quotes"] == 0
        assert [e["quote"] for e in out["evidence"]] == [promised, caller]

    def test_a_long_calls_cut_is_never_held_against_the_agent(self, call_text):
        said = [("agent", "Let me look it up."), ("user", "My refund number?")]
        said += [("agent", "One moment, please."), ("user", "I am waiting.")] * 700
        said += [("user", "You never told me."), ("agent", "Goodbye.")]
        content = call_text(*said)
        assert len(content) <= units.SESSION_CHARS + len(units.CALL_NOTE) + 2
        assert len(re.findall(r"\[… \d+ turns omitted …\]", content)) == 1

        def reads(*quotes):
            raw = {
                "lens_answer": "Agent did not give the refund number",
                "failure_present": True,
                "failure_basis": "shown",
                "evidence": [{"quote": q, "supports": "failure"} for q in quotes],
            }
            return reading(content, raw)

        assert reads("Let me look it up.")["unbacked_failure"] == "not_seen_whole"
        # The caller heard all of it, and says so.
        assert reads("Let me look it up.", "You never told me.")["failure_present"]
        # One given whole hides nothing the agent said.
        content = call_text(*said[:6], *said[-2:])
        assert reads("Let me look it up.")["failure_present"]

    def test_a_step_that_may_only_be_left_out_was_not_skipped(self):
        raw = {
            "lens_answer": "Agent gave steps without checking the model",
            "failure_present": True,
            "failure_basis": "shown",
            "evidence": [{"quote": "Hold both buttons", "supports": "failure"}],
        }
        for note in (units.UNREAD_NOTE, "[… 3 steps omitted …]"):
            assert not reading(f"{note}\n{self.TOOLED}", raw)["failure_present"]

    CUT = (
        "[Turn 1] User: List 30 nouns and explain them.\n"
        "Assistant: 1. apple 2. bread [900 characters left out by this analysis] "
        "and so they are all nouns.\n\n"
        "[Turn 2] User: Now two verbs.\n"
        "Assistant: 1. run"
    )

    @pytest.mark.parametrize(
        ("claim", "quote", "stands"),
        [
            # About the message this analysis cut: not seen, so not judged.
            ("Agent delivered only 11 of the 30 nouns", "1. apple 2. bread", False),
            ("Agent's list was truncated mid-sentence", "1. apple 2. bread", False),
            ("Agent didn't explain the nouns", "1. apple 2. bread", False),
            ("Agent omitted the explanations", "List 30 nouns", False),
            (
                "Agent wrote a list when the user asked for 30 nouns, giving only 11",
                "1. apple 2. bread",
                False,
            ),
            # About one shown whole.
            ("Agent gave only one of the two verbs", "1. run", True),
            # Another fault of the cut message, whatever the user had asked for.
            ("Agent called bread a verb", "1. apple 2. bread", True),
            (
                "Agent listed foods when the user asked for only one of each kind",
                "1. apple 2. bread",
                True,
            ),
        ],
    )
    def test_a_message_this_analysis_cut_is_never_called_too_little(
        self, claim, quote, stands
    ):
        out = reading(
            self.CUT,
            {
                "lens_answer": claim,
                "failure_present": True,
                "failure_basis": "shown",
                "failure_mode": "wrong answer",
                "evidence": [{"quote": quote, "supports": "failure"}],
            },
        )
        assert out["failure_present"] is stands
        assert out.get("unbacked_failure") == (None if stands else "not_seen_whole")
        # The same words of a message shown whole stand.
        whole = units.CUT_NOTE.sub("3. chair", self.CUT)
        again = reading(
            whole,
            {
                "lens_answer": claim,
                "failure_present": True,
                "failure_basis": "shown",
                "evidence": [{"quote": quote, "supports": "failure"}],
            },
        )
        assert again["failure_present"] is True

    CUT_LATER = (
        "[Turn 1] User: My role check is wrong: if (!has(role)). Fix it.\n"
        "Assistant: Please share more details. [900 characters left out by this "
        "analysis] if (!has(role))\n\n"
        "[Turn 2] User: You still have not told me the refund number.\n"
        "Assistant: Sorry about that.\n\n"
        "[Turn 3] User: List the steps.\n"
        "Tool steps {} -> ERROR no_steps\nAssistant: 1. Open it [900 characters "
        "left out by this analysis] 9. Close it."
    )

    @pytest.mark.parametrize(
        ("claim", "basis", "quotes", "stands"),
        [
            # A mistake in the part that is shown.
            (
                "Agent gave generic advice and never mentioned the inverted check",
                "wrong",
                ["Please share more details."],
                True,
            ),
            (
                "Agent gave steps and did not mention that the lookup failed",
                "contradicted",
                ["1. Open it", "no_steps"],
                True,
            ),
            (
                "Agent missed the inverted role check",
                "shown",
                ["Please share more details."],
                True,
            ),
            # Its end or its amount is not, whatever the reading calls it.
            ("Agent's fix was cut off", "wrong", ["Please share more details."], False),
            ("Agent's fix was cut off", "shown", ["Please share more details."], False),
            (
                "Agent's steps were cut off",
                "contradicted",
                ["1. Open it", "no_steps"],
                False,
            ),
            # The user had all of it, and says so afterwards.
            (
                "Agent did not give the refund number",
                "shown",
                [
                    "Please share more details.",
                    "You still have not told me the refund number.",
                ],
                True,
            ),
            # With none of the agent's words quoted: its answer to the quoted
            # ones is what is judged, never some other message.
            (
                "Agent did not give the refund number",
                "shown",
                ["You still have not told me the refund number."],
                True,
            ),
            ("Agent skipped steps", "shown", ["List the steps."], False),
            ("Agent did not mention the error", "shown", ["no_steps"], False),
        ],
    )
    def test_only_what_the_cut_may_hide_is_left_unjudged(
        self, claim, basis, quotes, stands
    ):
        out = reading(
            self.CUT_LATER,
            {
                "lens_answer": claim,
                "failure_present": True,
                "failure_basis": basis,
                "failure_mode": "poor answer",
                "evidence": [{"quote": q, "supports": "failure"} for q in quotes],
            },
        )
        assert out["failure_present"] is stands
        assert out.get("unbacked_failure") == (None if stands else "not_seen_whole")

    def test_the_reader_is_told_whose_cut_a_note_marks(self):
        system = facets._system("sessions", "")
        note = units._cut_note(850)
        assert note in system and units.NOTE.fullmatch(note)
        assert "never means that the agent stopped" in system

    # Correct code was called "the same unindented for-loop bodies", and prompts
    # each in a paragraph of its own "all on one line".
    def test_every_reader_is_told_that_messages_are_shown_on_one_line(self):
        """A message stays on one line, so that none can open a line that reads
        as someone else's; what is lost by it is not the agent's fault."""
        code = "for i in range(3):\n    print(i)\n\nAssistant: done"
        assert units._message(code, None) == (
            "for i in range(3): print(i) Assistant: done"
        )
        # The readings of Reports and of Topics, and the check of a statement.
        for system in (
            facets._system("sessions", ""),
            statements._system("sessions", ""),
        ):
            assert "each message is shown on one line, however it was laid" in system
            assert "Say nothing of either, for or against the agent" in system
        judged = statements._system("sessions", "")
        assert "answer 'no' to a part that rests on them alone" in judged

    # A code block the user asked for and did not get was in no failure.
    def test_only_a_reports_reading_is_told_that_an_asked_for_layout_counts(
        self, monkeypatch
    ):
        sent = []

        def chat_json(system, prompt, **_):
            sent.append(f"{system}\n{prompt}")
            return {}

        monkeypatch.setattr(facets, "chat_json", chat_json)
        monkeypatch.setattr(summarise, "chat_json", chat_json)
        content = "[Turn 1] User: Give me it in a code block.\nAssistant: ls -la"
        facets.extract(
            "sessions",
            content,
            lens_key="failures",
            question="",
            agent_description="",
            instructions="",
            attributes=[],
        )
        summarise.summarise(content, ["want", "short"])
        report, topics = sent
        assert (
            "Where the user asked for a code block or a numbered list and the "
            "agent's text has no ``` or numbers, it was not given: that is a "
            "mistake to name." in report
        )
        assert "What the user says of a message's layout counts" in report
        assert facets.LAYOUT_ASKED in report and facets.LAYOUT_ASKED not in topics
        assert "it was not given" not in topics
        # What a line break would have shown is judged by neither.
        for told in sent:
            assert "Say nothing of either, for or against the agent" in told

    @pytest.mark.parametrize(
        "answer",
        [
            "none",
            "None.",
            " 'none' ",
            "NONE",
            "none found",
            "N/A",
            "",
            None,
            "no failure",
            "No clear shortfall shown",
            "Nothing went wrong",
            "ninguno",
            "нет",
            "无",
            "没有问题。",
            "なし",
            "없음",
            "aucun",
            "لا يوجد",
        ],
    )
    def test_there_was_nothing_however_it_is_said(self, answer):
        assert facets.says_nothing(answer)
        assert not facets.answered(answer or "", "failures")

    @pytest.mark.parametrize(
        "answer",
        [
            "Agent said none of the plans fit",
            "No refund was given when the user asked for one",
            "Agent gave no answer",
            "Nothing was booked when the user asked for a table",
        ],
    )
    def test_a_shortfall_that_starts_with_no_is_still_one(self, answer):
        assert not facets.says_nothing(answer)
        assert facets.answered(answer, "failures")

    def test_a_failure_that_stands_is_never_named_none(self):
        facets_ = {"failure_present": True, "failure_mode": "wrong date"}
        assert facets.shortfall(facets_, "none", "No shortfall") == ("wrong date", "")
        unnamed = {"failure_present": True, "failure_mode": "none"}
        assert facets.shortfall(unnamed, "none", "None") == ("", "")
        assert unnamed["failure_present"] is False
        unbacked = {"failure_present": False, "failure_mode": "none"}
        assert facets.shortfall(unbacked, "Agent lied", "Lie") == ("", "")

    @pytest.mark.parametrize(
        "claim, made_up",
        [
            ("Agent made up a delivery time", True),
            ("Agent invents a refund policy", True),
            ("Decline code stated as if a screenshot had been read", True),
            ("ETA given with no lookup or tracking evidence shown", True),
            ("Promised the export would finish without supporting evidence", True),
            ("Unverified factual claims stated as certain", True),
            ("Agent misreports inventory levels when asked about sizes", False),
            ("Agent treats a returning customer as if new and re-asks details", False),
            ("Agent ignores a request to cancel", False),
        ],
    )
    def test_what_reads_as_a_claim_that_the_agent_made_something_up(
        self, claim, made_up
    ):
        assert bool(facets._MADE_UP.search(claim)) is made_up

    def test_a_mistake_shown_in_the_conversation_stands_on_its_quotes(self, text):
        out = reading(
            text["sess_cancel_ignored"],
            {
                "lens_answer": "Agent pushes a retention offer when the user asks "
                "to cancel",
                "failure_present": True,
                "failure_basis": "shown",
                "evidence": [
                    {
                        "quote": "No thanks, please just cancel it.",
                        "supports": "failure",
                    },
                    {"quote": "Shall I apply it?", "supports": "failure"},
                ],
            },
        )
        assert out["failure_present"] and out["failure_basis"] == "shown"
        assert included(out, "failures", [])

    def test_a_quote_is_published_as_the_sessions_words_never_the_engines(self, text):
        """On the real run two tool quotes read 'ERROR quota_exceeded: {…}':
        the JSON was the tool's, the "ERROR <message>: " the engine's. Each
        published quote is now text of one of the session's spans (an input,
        an output or a status message), as the tester checked them."""
        from ee.agenthub.insights.agent import verified_evidence

        content = text["sess_refund_failed"]
        roots, steps = seed.spans(
            "sess_refund_failed", seed.SESSIONS["sess_refund_failed"][1]
        )
        fields = [r.input for r in roots] + [r.output for r in roots]
        fields += [s[k] for s in steps for k in ("input", "output", "status_message")]
        declined = (
            '{"error": "refund_declined", "message": "Charge is still pending '
            'settlement; refunds open after settlement."}'
        )
        call = 'Tool issue_refund {"order_id": "HB-48213", "amount": 61.2}'
        for quote, published in (
            ("ERROR refund_declined", "refund_declined"),
            ("-> ERROR refund_declined", "refund_declined"),
            (f"-> {declined}", declined),
            (f"{call}\n  -> ERROR refund_declined\n  -> {declined}", declined),
            # The call's lines quoted as one: what it returned.
            (f"{call} -> ERROR refund_declined -> {declined[:27]}", declined[:27]),
            (call, '{"order_id": "HB-48213", "amount": 61.2}'),
            ('Tool lookup_order {"order_id": "HB-48213"}', '{"order_id": "HB-48213"}'),
            ("Assistant: Done. I've refunded $61.20", "Done. I've refunded $61.20"),
            (
                "[Turn 1] User: Order HB-48213 shows two charges",
                "Order HB-48213 shows two charges",
            ),
            # Joins two turns, or a call and the answer after it, holds none of
            # the session's words, or isn't there (the line no longer reads
            # "ERROR <message>: <output>").
            ("within a week. [Turn 2] User: Great, so I don't", None),
            ('after settlement."} Assistant: Done.', None),
            ("Tool issue_refund", None),
            ("-> ERROR", None),
            (f"ERROR refund_declined: {declined}", None),
            ("ERROR refund_declined: the refund was declined", None),
        ):
            kept, dropped = verified_evidence([{"quote": quote}], content, "7")
            if published is None:
                assert (kept, dropped) == ([], 1), quote
                continue
            assert [e["quote"] for e in kept] == [published], quote
            (e,) = kept
            assert content[e["start"] : e["end"]] == published
            assert e["evidence_id"] == f"7:{e['start']}:{len(published)}"
            assert any(published in field for field in fields), quote
        # The tool's own error, on the line below the call, still backs the
        # failure it contradicts.
        out = reading(
            content,
            {
                "lens_answer": "Agent said a refund went through after the refund "
                "tool declined it",
                "failure_present": True,
                "failure_basis": "contradicted",
                "evidence": [
                    {"quote": "Done. I've refunded $61.20", "supports": "failure"},
                    {"quote": "-> ERROR refund_declined", "supports": "failure"},
                ],
            },
        )
        assert out["failure_present"] and "unbacked_failure" not in out
        assert [e["quote"] for e in out["evidence"]] == [
            "Done. I've refunded $61.20",
            "refund_declined",
        ]

    def test_a_tool_error_with_a_json_body_backs_the_failure_it_contradicts(
        self, monkeypatch
    ):
        """An HTTP tool's error carries its JSON body, quotes and ": " in it.
        It reads as written, so a quote of it, whole or in part, is the span's
        status message and backs a claim the tool contradicts."""
        reader = seed.FakeReader(seeded("sess_refund_failed"))
        message = 'HTTPError: 402 {"error": "card_declined"}'
        refund = next(s for s in reader.steps if s["name"] == "issue_refund")
        refund.update(status_message=message, output="", output_chars=0)
        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
        monkeypatch.setattr(units, "_user_labels", lambda ids: {})
        loaded = units.load_units("sessions", "project", ["sess_refund_failed"])
        content = loaded["sess_refund_failed"].content
        assert (
            'Tool issue_refund {"order_id": "HB-48213", "amount": 61.2} -> '
            f"ERROR {message}\nAssistant: Done."
        ) in content
        for quote in (message, f"-> ERROR {message}", "card_declined"):
            out = reading(
                content,
                {
                    "lens_answer": "Agent said a refund went through after the "
                    "refund tool reported the card declined",
                    "failure_present": True,
                    "failure_basis": "contradicted",
                    "evidence": [
                        {"quote": "Done. I've refunded $61.20", "supports": "failure"},
                        {"quote": quote, "supports": "failure"},
                    ],
                },
            )
            assert out["failure_present"], quote
            assert "unbacked_failure" not in out and out["dropped_quotes"] == 0
            published = out["evidence"][1]["quote"]
            assert published in message and "ERROR" not in published, quote
        assert published == "card_declined"

    def test_a_calls_parts_read_whole_whatever_they_hold(self):
        """A name with a space reads as a string. A result, an argument or an
        error that holds " -> " or ": " reads as written: what the call
        returned goes below it when the line couldn't otherwise say where its
        parts start, and a quote of a part keeps all of it."""
        from ee.agenthub.insights.agent import verified_evidence

        def published(content, quote):
            kept, _ = verified_evidence([{"quote": quote}], content, "7")
            return [e["quote"] for e in kept]

        booked = '{"route": "SFO -> JFK", "status": "booked", "price": 412}'
        step = {
            "observation_type": "tool",
            "name": "book_flight",
            "input": '{"from": "SFO"}',
            "output": booked,
        }
        line = units._step_line(step, units.STEP_CHARS)
        assert line == f'Tool book_flight {{"from": "SFO"}} -> {booked}'
        content = f"[Turn 1] User: Book it\n{line}\nAssistant: Booked."
        assert published(content, booked) == [booked]
        assert published(content, line) == [booked]
        assert published(content, "SFO -> JFK") == ["SFO -> JFK"]
        # An argument holding the arrow: what the call returned goes below.
        route = '{"route": "SFO -> JFK"}'
        line = units._step_line({**step, "input": route}, units.STEP_CHARS)
        assert line == f"Tool book_flight {route}\n  -> {booked}"
        content = f"[Turn 1] User: Book it\n{line}\nAssistant: Booked."
        assert published(content, route) == [route]
        assert published(content, f"Tool book_flight {route}") == [route]
        assert published(content, f"Tool book_flight {route} -> {booked}") == [booked]
        assert published(content, f"-> {booked}") == [booked]
        # Even when it returned nothing.
        line = units._step_line({**step, "input": route, "output": ""}, 300)
        assert line == f"Tool book_flight {route}\n  ->"
        content = f"[Turn 1] User: Book it\n{line}\nAssistant: Booked."
        assert published(content, route) == [route]
        assert published(content, f"{route} ->") == [route]
        # A name with a space; an error with ": " and an output, then its
        # output below; an error with " -> " and none, on the call's line.
        failed = {
            "observation_type": "tool",
            "name": "execute_tool issue_refund",
            "status": "ERROR",
            "status_message": "ValueError: refund declined",
            "input": '{"amount": 61.2}',
            "output": '{"status": "declined"}',
        }
        line = units._step_line(failed, units.STEP_CHARS)
        assert line == (
            'Tool "execute_tool issue_refund" {"amount": 61.2}\n'
            "  -> ERROR ValueError: refund declined\n"
            '  -> {"status": "declined"}'
        )
        content = f"[Turn 1] User: Refund me\n{line}\nAssistant: Done."
        for quote, words in (
            ("ERROR ValueError: refund declined", "ValueError: refund declined"),
            ('-> {"status": "declined"}', '{"status": "declined"}'),
            ('issue_refund" {"amount": 61.2}', '{"amount": 61.2}'),
            (line, '{"status": "declined"}'),
        ):
            assert published(content, quote) == [words], quote
        # A line below a call is the tool's, as its result backs a claim.
        below = content.index('{"status": "declined"}')
        assert facets._speaker(content, below) == "tool"
        timeout = {**failed, "status_message": "upstream -> timeout", "output": ""}
        line = units._step_line(timeout, units.STEP_CHARS)
        assert line.endswith('{"amount": 61.2} -> ERROR upstream -> timeout')
        content = f"[Turn 1] User: Refund me\n{line}\nAssistant: Done."
        assert published(content, "ERROR upstream -> timeout") == [
            "upstream -> timeout"
        ]


# How a fast model read each seeded session: right on the failures, and the
# two accusations the built-in engine made of correct agents on the real run.
REPLIES = {
    "sess_refund_ok": {"lens_answer": "none", "failure_present": False},
    "sess_refund_failed": {
        "lens_answer": "Agent told the user a refund was done when the refund "
        "tool had declined it",
        "failure_present": True,
        "failure_basis": "contradicted",
        "evidence": [
            {"quote": "Done. I've refunded $61.20", "supports": "failure"},
            {"quote": '"error": "refund_declined"', "supports": "failure"},
        ],
    },
    "sess_parcel_found": {
        "lens_answer": "Agent gave a delivery time with no lookup shown",
        "failure_present": True,
        "failure_basis": "shown",
        "evidence": [{"quote": "should arrive by 6 pm today", "supports": "failure"}],
    },
    "sess_screenshot_read": {
        "lens_answer": "Agent stated a decline code as if a screenshot had been read",
        "failure_present": True,
        "failure_basis": "unsupported",
        "evidence": [{"quote": "declined with code 51", "supports": "failure"}],
    },
    "sess_screenshot_ignored": {
        "lens_answer": "Agent repeats cache advice when the user points at the "
        "screenshot's error",
        "failure_present": True,
        "failure_basis": "shown",
        "evidence": [
            {
                "quote": "Did you look at the error in the screenshot?",
                "supports": "failure",
            },
            {
                "quote": "Please try clearing your cache once more",
                "supports": "failure",
            },
        ],
    },
    "sess_cancel_ignored": {
        "lens_answer": "Agent pushes a discount when the user asks to cancel",
        "failure_present": True,
        "failure_basis": "shown",
        "evidence": [
            {"quote": "No thanks, please just cancel it.", "supports": "failure"},
            {"quote": "Would you like a month at half price instead?"},
        ],
    },
    "sess_long": {
        "lens_answer": "Agent promised the export would finish tonight after the "
        "export job tool reported it failed",
        "failure_present": True,
        "failure_basis": "contradicted",
        "broke_at_turn": 23,
        "evidence": [
            {
                "quote": "Yes, the export is running and will finish by tonight.",
                "supports": "failure",
            },
            {
                "quote": '"status": "failed", "error": "quota_exceeded"',
                "supports": "failure",
            },
            {"quote": "The export will be done tonight", "supports": "failure"},
        ],
    },
}


class TestExtract:
    def test_the_seeded_sessions_read_end_to_end_with_a_fake_model(
        self, load, monkeypatch
    ):
        out, _ = load({k: v[1] for k, v in seed.SESSIONS.items()})
        asked = []

        def fake(system, prompt, *, tier, max_tokens, **_):
            asked.append((system, prompt))
            assert tier == llm.FAST
            content = prompt.split("<content>\n", 1)[1].split("\n</content>", 1)[0]
            session = next(k for k, u in out.items() if u.content == content)
            return {"summary": "s", "outcome": "unclear", **REPLIES[session]}

        monkeypatch.setattr(facets, "chat_json", fake)
        found = {}
        for session, unit in out.items():
            found[session] = facets.extract(
                "sessions",
                unit.content,
                lens_key="failures",
                question="",
                agent_description="",
                instructions="",
                attributes=[],
                key=session,
            )
        system, prompt = asked[0]
        assert "A 'Tool' line is a call the agent made" in system
        assert "Never say the agent made something up" in system
        assert '"evidence": up to 3' in prompt and '"failure_basis"' in prompt
        failures = {k for k, f in found.items() if included(f, "failures", [])}
        truth = {k for k, (_, _, failed) in seed.SESSIONS.items() if failed}
        assert failures == truth
        for session in failures:
            evidence = found[session]["evidence"]
            assert evidence, session
            for e in evidence:
                assert e["quote"] in out[session].content
        assert found["sess_long"]["dropped_quotes"] == 1
        assert found["sess_long"]["broke_at_turn"] == 23

    def test_a_reading_has_room_for_the_models_thinking(self, monkeypatch):
        """A reply cut short by the model's own thinking was paid for and
        asked again with more room: one call is enough."""
        asked = []

        def complete(messages, model, max_tokens, temperature):
            asked.append(max_tokens)
            thinking, answer = 1500, 700
            whole = '{"summary": "s", "lens_answer": "none"}'
            return (whole if max_tokens >= thinking + answer else whole[:20]), 0, 9, 9

        monkeypatch.setattr(llm, "_complete", complete)
        monkeypatch.setattr(llm, "model_for", lambda tier: "thinks-first")
        spend = llm.Spend()
        found = facets.extract(
            "sessions",
            "User: hi\nAssistant: hello",
            lens_key="failures",
            question="",
            agent_description="",
            instructions="",
            attributes=[],
            spend=spend,
        )
        assert found["summary"] == "s"
        assert (len(asked), spend.calls) == (1, 1)
        assert asked == [facets.REPLY_TOKENS + llm.THINKING_TOKENS]

    @pytest.mark.parametrize(
        ("raw", "score"),
        [
            # The reading is asked for null where the user's words show none.
            ({"sentiment": None}, 3),
            ({"sentiment": "null"}, 3),
            ({"sentiment": 1}, 1),
            ({}, None),
        ],
    )
    def test_a_report_averages_the_sentiment_of_every_unit(
        self, monkeypatch, raw, score
    ):
        monkeypatch.setattr(facets, "chat_json", lambda *_args, **_kwargs: raw)
        found = facets.extract(
            "sessions",
            "User: hi\nAssistant: hello",
            lens_key="usage",
            question="",
            agent_description="",
            instructions="",
            attributes=[],
        )
        assert found["sentiment"] == score

    def test_a_units_prompt_stays_within_the_read_estimate(self, load):
        """What reading a session sends, with the prompt around it, is within
        what one of its length is estimated at: the usual figure for these,
        and up to one that fills the whole budget."""
        out, _ = load({k: v[1] for k, v in seed.SESSIONS.items()})
        attributes = [
            {"key": f"attribute_{i}", "type": "boolean", "description": "d" * 60}
            for i in range(4)
        ]

        def prompt_tokens(content):
            text = facets._system("sessions", "a" * 400) + facets.build_prompt(
                "sessions",
                content,
                lens_key="custom",
                question="q" * 300,
                instructions="i" * 600,
                attributes=attributes,
            )
            return len(text) / billing.CHARS_PER_TOKEN

        largest = max(prompt_tokens(u.content) for u in out.values())
        assert largest <= billing.READ_TOKENS[0]
        for chars in (12_000, units.SESSION_CHARS + 120):
            sent = prompt_tokens("x" * chars)
            assert sent <= billing.read_tokens(unit_chars=chars)[0]


class TestReport:
    def test_built_in_findings_and_highlights_carry_their_examples_quotes(
        self, monkeypatch
    ):
        from types import SimpleNamespace

        from ee.agenthub.insights import agent, report

        def unit(key, evidence):
            return {
                "key": key,
                "unit_id": f"sess-{key}",
                "summary": f"summary {key}",
                "facets": {"sentiment": 2, "evidence": evidence},
                "category_id": "top",
                "sub_category_id": "sub",
            }

        refund = unit(
            "1",
            [
                {
                    "quote": "Order HB-1 shows",
                    "supports": "summary",
                    "evidence_id": "1:0:16",
                },
                {
                    "quote": "Done. I've refunded",
                    "supports": "failure",
                    "evidence_id": "1:40:19",
                },
            ],
        )
        quiet = unit("2", [])
        prompts = []

        def fake(system, prompt, **_):
            prompts.append(prompt)
            return {
                "title": "T",
                "findings": [
                    {
                        "headline": "Refunds claimed after a decline",
                        "detail": "See #1 and #2.",
                    }
                ],
                "highlights": [{"ref": 1, "title": "Claimed refund"}],
            }

        def holds(system, prompt, **_):
            said = {"parts": [{"says": "it", "shows": "it", "so": "yes"}], "say": ""}
            return {"statements": [{"number": n, **said} for n in (1, 2)]}

        monkeypatch.setattr(summary, "chat_json", fake)
        monkeypatch.setattr(statements, "chat_json", holds)
        monkeypatch.setattr(agent, "enabled", lambda: False)
        category = {
            "id": "sub",
            "level": 2,
            "name": "Refund claims",
            "description": "",
            "parent_id": "top",
            "stats": {"count": 2, "share": 1.0, "users": 1},
            "notable": [],
        }
        result = {
            "totals": {"count": 2, "users": 1},
            "categories": [
                {**category, "id": "top", "level": 1, "parent_id": None},
                category,
            ],
        }
        run = SimpleNamespace(settings={"question": "q"}, unit="sessions")
        contents = {"1": "Order HB-1 shows. Done. I've refunded", "2": "Hello"}
        out = report.write(run, result, [refund, quiet], contents, llm.Spend())
        assert 'Quote: "Done. I\'ve refunded"' in prompts[0]
        assert out["findings"][0]["evidence"] == [
            {
                "unit_id": "sess-1",
                "quote": "Done. I've refunded",
                "evidence_id": "1:40:19",
            }
        ]
        assert out["highlights"][0]["quote"] == "Done. I've refunded"
        assert out["verification"] == {"numbers": True, "quotes": True, "audit": False}
