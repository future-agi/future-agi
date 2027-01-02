"""Reading pasted or uploaded transcripts, and naming the line that fails."""

import json

import pytest

from simulate.utils.transcript_parse import (
    ParsedTurn,
    TranscriptError,
    parse_transcript,
)


def _turns(text, form):
    return [(turn.role, turn.text) for turn in parse_transcript(text, form).turns]


def _fails(text, form):
    with pytest.raises(TranscriptError) as caught:
        parse_transcript(text, form)
    return str(caught.value)


class TestJson:
    def test_reads_a_list_of_messages_and_leaves_out_system_and_tool_ones(self):
        text = json.dumps(
            [
                {"role": "system", "content": "You are a refund agent."},
                {"role": "user", "content": "Refund order 42"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
                {"role": "tool", "content": '{"ok": true}'},
                {"role": "assistant", "content": "Done."},
            ]
        )
        parsed = parse_transcript(text, "json")
        assert parsed.turns == (
            ParsedTurn("user", "Refund order 42"),
            ParsedTurn("agent", "Done."),
        )
        assert parsed.left_out == 3

    def test_reads_an_object_with_messages_and_content_parts(self):
        text = json.dumps(
            {
                "id": "x",
                "messages": [
                    {
                        "role": "human",
                        "content": [
                            {"type": "text", "text": "Hi"},
                            {"type": "image_url", "image_url": {"url": "data:"}},
                        ],
                    },
                    {"role": "AI", "text": "Hello"},
                ],
            }
        )
        assert _turns(text, "json") == [("user", "Hi"), ("agent", "Hello")]

    def test_bad_json_names_its_line(self):
        assert _fails('[\n  {"role": "user",\n  "content": }\n]', "json").startswith(
            "Line 3: Not valid JSON"
        )

    def test_a_bad_message_names_the_line_it_starts_on(self):
        text = (
            "[\n"
            '  {"role": "user", "content": "Hi"},\n'
            '  {"role": "agent", "content": "Hello"},\n'
            '  {"role": "manager", "content": "Hm"}\n'
            "]"
        )
        assert (
            _fails(text, "json")
            == "Line 4: Unknown speaker 'manager': use User or Agent."
        )

    def test_a_message_without_content_names_its_line(self):
        text = (
            '{"messages": [\n {"role": "user", "content": "Hi"},\n {"role": "user"}\n]}'
        )
        assert _fails(text, "json") == "Line 3: A message has no content."

    def test_json_nested_too_deeply_is_refused_not_crashed(self):
        assert _fails("[" * 100_000 + "]" * 100_000, "json") == (
            "Not valid JSON: it is nested too deeply."
        )

    def test_an_escaped_nul_is_dropped(self):
        text = json.dumps([{"role": "user", "content": "hi\u0000 there"}])
        assert "\\u0000" in text
        assert _turns(text, "json") == [("user", "hi there")]

    def test_reads_gemini_parts_messages(self):
        text = json.dumps(
            [
                {
                    "role": "user",
                    "parts": [
                        {"text": "Need help with order 42."},
                        {"inlineData": {"mimeType": "image/png", "data": "abc"}},
                        {"text": "It arrived damaged."},
                    ],
                },
                {
                    "role": "model",
                    "parts": [{"text": "I can process a replacement right away."}],
                },
            ]
        )
        assert _turns(text, "json") == [
            ("user", "Need help with order 42.\nIt arrived damaged."),
            ("agent", "I can process a replacement right away."),
        ]

    def test_none_text_column_falls_through_to_parts(self):
        text = json.dumps(
            [
                {
                    "role": "user",
                    "content": None,
                    "parts": [{"text": "Need help with my booking."}],
                },
                {
                    "role": "model",
                    "text": None,
                    "parts": [{"text": "Happy to help."}],
                },
            ]
        )
        assert _turns(text, "json") == [
            ("user", "Need help with my booking."),
            ("agent", "Happy to help."),
        ]

    def test_none_text_column_and_none_parts_is_still_refused(self):
        text = json.dumps([{"role": "user", "content": None, "parts": None}])
        assert _fails(text, "json") == "Line 1: A message has no content."

    def test_not_a_list_of_messages(self):
        assert _fails('{"turns": []}', "json").startswith(
            "Line 1: Expected a list of messages"
        )


class TestText:
    def test_reads_speakers_and_joins_continuation_lines(self):
        text = (
            "User: My order arrived broken.\n"
            "It is order 42.\n"
            "\n"
            "Agent: Sorry to hear that. See https://help.example.com/returns\n"
            "System: tool call refund(42)\n"
            "  refund ok\n"
            "customer: Thanks\n"
        )
        parsed = parse_transcript(text, "text")
        assert [(t.role, t.text) for t in parsed.turns] == [
            ("user", "My order arrived broken.\nIt is order 42."),
            ("agent", "Sorry to hear that. See https://help.example.com/returns"),
            ("user", "Thanks"),
        ]
        assert parsed.left_out == 1

    def test_a_line_starting_with_a_link_or_a_time_is_not_a_speaker(self):
        text = "User: see\nhttps://example.com/x\nAgent: at\n10:30 then"
        assert _turns(text, "text") == [
            ("user", "see\nhttps://example.com/x"),
            ("agent", "at\n10:30 then"),
        ]

    def test_an_unknown_speaker_names_its_line(self):
        text = "User: hi\nAgent: hello\nManager: let me see"
        assert (
            _fails(text, "text")
            == "Line 3: Unknown speaker 'Manager': use User or Agent."
        )

    def test_an_unknown_speaker_before_any_turn_names_its_line(self):
        text = "\n\nManager: let me see\nUser: hi"
        assert (
            _fails(text, "text")
            == "Line 3: Unknown speaker 'Manager': use User or Agent."
        )

    @pytest.mark.parametrize(
        "text, expected",
        [
            (
                "User: e2e-ask-0: where is my refund\nManager: let me check",
                "Line 2: Unknown speaker 'Manager': use User or Agent.",
            ),
            (
                "User: hi\nSupervisor: I will take over",
                "Line 2: Unknown speaker 'Supervisor': use User or Agent.",
            ),
            (
                "User: hi\nCaller 2: I also need help",
                "Line 2: Unknown speaker 'Caller 2': use User or Agent.",
            ),
            (
                "User: hi\n[10:31] Manager: let me check",
                "Line 2: Unknown speaker 'Manager': use User or Agent.",
            ),
            (
                "System: prompt\nManager: let me check\nUser: hi",
                "Line 2: Unknown speaker 'Manager': use User or Agent.",
            ),
        ],
    )
    def test_mid_turn_unknown_speakers_are_still_refused(self, text, expected):
        assert _fails(text, "text") == expected

    def test_mid_turn_word_colon_lines_stay_part_of_open_turn(self):
        text = (
            "User: I want a refund.\n"
            "Order: 123\n"
            "Time: 10:30\n"
            "URL: https://help.example.com/orders/123\n"
            "Agent: Sure, I started it.\n"
            "Note: your refund takes 3-5 days\n"
            "Step 1: check your email\n"
            "Status: OK\n"
            '{"refund_id": "rf_1", "status": "pending"}\n'
            "order_id: 123\n"
        )
        assert _turns(text, "text") == [
            (
                "user",
                "I want a refund.\n"
                "Order: 123\n"
                "Time: 10:30\n"
                "URL: https://help.example.com/orders/123",
            ),
            (
                "agent",
                "Sure, I started it.\n"
                "Note: your refund takes 3-5 days\n"
                "Step 1: check your email\n"
                "Status: OK\n"
                '{"refund_id": "rf_1", "status": "pending"}\n'
                "order_id: 123",
            ),
        ]

    def test_unlisted_mid_turn_word_colon_lines_stay_part_of_open_turn(self):
        text = (
            "User: I am filling out the intake form.\n"
            "Question: Does the warranty cover water damage?\n"
            "Symptom: Screen flickers after charging\n"
            "Agent: Here is what I found.\n"
            "Answer: Accidental damage requires the extended plan.\n"
            "Greeting: Hope that helps!\n"
        )
        assert _turns(text, "text") == [
            (
                "user",
                "I am filling out the intake form.\n"
                "Question: Does the warranty cover water damage?\n"
                "Symptom: Screen flickers after charging",
            ),
            (
                "agent",
                "Here is what I found.\n"
                "Answer: Accidental damage requires the extended plan.\n"
                "Greeting: Hope that helps!",
            ),
        ]

    def test_unlisted_label_before_any_turn_is_still_refused(self):
        text = "Question: Can I return this?\nUser: hi"
        assert (
            _fails(text, "text")
            == "Line 1: Unknown speaker 'Question': use User or Agent."
        )

    def test_timestamped_unlisted_label_mid_turn_is_still_refused(self):
        text = "User: hi\n[10:31] Question: Can I return this?"
        assert (
            _fails(text, "text")
            == "Line 2: Unknown speaker 'Question': use User or Agent."
        )

    def test_leading_timestamps_before_speakers_are_stripped(self):
        text = (
            "[10:31] Customer: hi\n"
            "[10:31:05] Agent: hello, how can I help?\n"
            "(10:32) User: check order 42\n"
            "10:32 AM Assistant: checking now\n"
            "10:33:10 PM - Bot: done\n"
        )
        assert _turns(text, "text") == [
            ("user", "hi"),
            ("agent", "hello, how can I help?"),
            ("user", "check order 42"),
            ("agent", "checking now"),
            ("agent", "done"),
        ]

    def test_text_before_any_speaker_names_its_line(self):
        assert _fails("\nhello there\nUser: hi", "text") == (
            "Line 2: Expected a speaker, such as 'User:' or 'Agent:', at the start "
            "of the line."
        )

    def test_crlf_and_a_byte_order_mark_are_read(self):
        assert _turns("\ufeffUser: hi\r\nAgent: hello\r\n", "text") == [
            ("user", "hi"),
            ("agent", "hello"),
        ]


class TestCsv:
    def test_reads_rows_with_a_quoted_multiline_cell(self):
        text = (
            "\ufeffSpeaker,Message,at\r\n"
            'customer,"Line one\r\nline two",1\r\n'
            "system,prompt,2\r\n"
            ",,\r\n"
            "assistant,Done,3\r\n"
        )
        parsed = parse_transcript(text, "csv")
        assert [(t.role, t.text) for t in parsed.turns] == [
            ("user", "Line one\r\nline two"),
            ("agent", "Done"),
        ]
        assert parsed.left_out == 1

    def test_a_header_without_role_or_text_names_line_1(self):
        assert _fails("who,said\nuser,hi", "csv").startswith(
            "Line 1: The first row must name a role column"
        )

    def test_a_bad_row_names_its_first_line(self):
        text = 'role,text\nuser,"hi\nthere"\nagent,hello\nboss,no\n'
        assert (
            _fails(text, "csv") == "Line 5: Unknown speaker 'boss': use User or Agent."
        )

    def test_a_short_row_names_its_line(self):
        assert _fails("role,text\nuser,hi\nagent\n", "csv") == (
            "Line 3: The row has fewer cells than the header."
        )

    def test_a_row_without_a_speaker_names_its_line(self):
        assert _fails("role,text\n,hi\n", "csv") == "Line 2: No speaker is given."

    def test_a_long_unknown_speaker_is_cut_in_the_refusal(self):
        role = "x" * 31 + " my account number is 123"
        assert _fails(f"role,text\n{role},hi\n", "csv") == (
            f"Line 2: Unknown speaker '{'x' * 30}…': use User or Agent."
        )


@pytest.mark.parametrize("form", ["json", "text", "csv"])
def test_empty_input_is_refused(form):
    assert _fails("  \n ", form) == "The transcript is empty."


def test_a_transcript_with_only_system_messages_is_refused():
    assert _fails("System: prompt\n", "text") == (
        "No message from the user or the agent was found."
    )
