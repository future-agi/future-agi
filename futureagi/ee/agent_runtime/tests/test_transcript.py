"""What the model reads in a v2 run: append-only, whole replies, final receipts."""

import copy

import pytest

from ee.agent_runtime.transcript import (
    NOT_RUN,
    Transcript,
    content_tokens,
    message_tokens,
)
from ee.evals.llm.agent_evaluator.context import budget

pytestmark = pytest.mark.unit

PREFIX = [
    {"role": "system", "content": "You are Falcon."},
    {"role": "user", "content": "How many traces failed?"},
]


def call(number, arguments="{}", **extra):
    return {
        "id": f"toolu_{number}",
        "type": "function",
        "function": {"name": "search_traces", "arguments": arguments},
        **extra,
    }


def step(transcript, number, *texts, receipt="receipt", **kwargs):
    """A reply with one tool call per text, answered in order."""
    transcript.add_reply(number, "", [call(f"{number}-{n}") for n in range(len(texts))])
    for position, text in enumerate(texts):
        transcript.answer(
            position, text, receipt=receipt, handle=f"r{number}{position}", **kwargs
        )


def test_every_request_starts_with_the_one_before():
    transcript = Transcript(PREFIX)
    seen = [transcript.messages()]
    step(transcript, 1, "three failed", "two were slow")
    seen.append(transcript.messages())
    transcript.add_reply(2, "I think it is three.")
    transcript.add_note("Give your final answer now.")
    seen.append(transcript.messages())
    transcript.add_reply(3, "Three.")
    seen.append(transcript.messages())

    for earlier, later in zip(seen, seen[1:], strict=False):
        assert later[: len(earlier)] == earlier
    assert [message["role"] for message in seen[-1]] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
        "assistant",
        "user",
        "assistant",
    ]


def test_a_reply_goes_back_as_the_provider_sent_it():
    raw = '{"query":  "a",\n "query": "b"}'  # not what json.dumps would write
    thinking = [{"type": "thinking", "thinking": "Look.", "signature": "s1"}]
    transcript = Transcript(PREFIX)
    transcript.add_reply(
        1,
        "Let me look. \n",
        [call("abc", raw, extra_content={"google": {"thought_signature": "t"}})],
        {"thinking_blocks": thinking},
    )
    transcript.answer(0, "found")

    reply = transcript.messages()[2]
    assert reply["thinking_blocks"] == thinking
    [sent] = reply["tool_calls"]
    assert sent["id"] == "toolu_abc"
    assert sent["function"]["arguments"] == raw
    assert sent["extra_content"] == {"google": {"thought_signature": "t"}}
    # Some upstreams refuse trailing whitespace in history.
    assert reply["content"] == "Let me look."
    assert transcript.messages()[3]["tool_call_id"] == "toolu_abc"


def test_a_request_never_holds_a_tool_call_without_an_answer():
    transcript = Transcript(PREFIX)
    transcript.add_reply(1, "", [call(1), call(2)])
    transcript.answer(1, "second")

    answers = transcript.messages()[3:]
    assert [(a["tool_call_id"], a["content"]) for a in answers] == [
        ("toolu_1", NOT_RUN),
        ("toolu_2", "second"),
    ]


def test_answers_keep_the_order_of_the_calls():
    transcript = Transcript(PREFIX)
    transcript.add_reply(1, "", [call(1), call(2)])
    transcript.answer(1, "second")
    transcript.answer(0, "first")

    assert [m["content"] for m in transcript.messages()[3:]] == ["first", "second"]


def test_nobody_outside_can_change_what_was_read():
    given = copy.deepcopy(PREFIX)
    transcript = Transcript(given)
    step(transcript, 1, "three failed")
    given[0]["content"] = "changed"
    transcript.messages()[3]["content"] = "changed"

    assert transcript.messages()[0]["content"] == "You are Falcon."
    assert transcript.messages()[3]["content"] == "three failed"


def test_the_oldest_results_become_receipts_first_and_only_as_many_as_needed():
    transcript = Transcript(PREFIX)
    for number in (1, 2, 3):
        step(transcript, number, "x" * 3500)
    before = transcript.entry_tokens

    transcript.trim(before - 500)

    tools = [m["content"] for m in transcript.messages() if m["role"] == "tool"]
    assert tools == ["receipt", "x" * 3500, "x" * 3500]
    assert transcript.trimmed == 1
    assert not transcript.shows("r10")
    assert transcript.shows("r20")


def test_the_newest_step_and_all_replies_and_notes_stay():
    transcript = Transcript(PREFIX)
    step(transcript, 1, "old " * 900)
    transcript.add_note("a note " * 200)
    step(transcript, 2, "new " * 900, "new too " * 900)

    transcript.trim(0)

    messages = transcript.messages()
    assert messages[3]["content"] == "receipt"
    assert messages[4]["content"] == "a note " * 200
    assert messages[6]["content"] == "new " * 900
    assert messages[7]["content"] == "new too " * 900


def test_a_receipt_stays_a_receipt():
    transcript = Transcript(PREFIX)
    step(transcript, 1, "old " * 900)
    step(transcript, 2, "new " * 900)
    transcript.trim(0)
    first = transcript.messages()[3]
    step(transcript, 3, "newer " * 900)
    transcript.trim(0)

    assert transcript.messages()[3] == first
    assert transcript.trimmed == 2


def test_a_result_the_newest_step_points_at_is_not_trimmed():
    transcript = Transcript(PREFIX)
    step(transcript, 1, "the evidence " * 400)
    step(transcript, 2, "something else " * 400)
    transcript.add_reply(3, "", [call("3")])
    transcript.answer(0, "Same as r10, read again just now.", same_as="r10")

    transcript.trim(0)
    assert transcript.shows("r10")
    assert not transcript.shows("r20")

    # Once that step is an old one, it can go as well.
    step(transcript, 4, "next")
    transcript.trim(0)
    assert not transcript.shows("r10")


@pytest.mark.parametrize(
    "message",
    [
        {"role": "user", "content": "word " * 700},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look " * 100},
                {"type": "image_url", "image_url": {"url": "data:" + "A" * 90000}},
                {"type": "input_audio", "input_audio": {"data": "B" * 90000}},
                {"type": "file", "file": {"file_data": "C" * 90000}},
                {"type": "other", "value": "x" * 70},
            ],
        },
        {"role": "assistant", "content": None},
    ],
)
def test_messages_are_counted_with_the_numbers_of_the_evaluator(message):
    assert content_tokens(message["content"]) == budget.content_tokens(
        message["content"]
    )
    assert message_tokens(message) == budget.message_tokens(message)


def test_arguments_and_thinking_are_counted():
    plain = {"role": "assistant", "content": "Look."}
    with_call = {**plain, "tool_calls": [call(1, '{"query": "%s"}' % ("q" * 7000))]}
    with_thinking = {**plain, "thinking_blocks": [{"thinking": "t" * 7000}]}

    assert message_tokens(with_call) >= budget.message_tokens(with_call)
    assert message_tokens(with_call) > message_tokens(plain) + 1900
    assert message_tokens(with_thinking) > message_tokens(plain) + 1900
