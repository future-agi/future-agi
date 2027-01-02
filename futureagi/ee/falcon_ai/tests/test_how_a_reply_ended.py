"""A reply that failed, was cut off or holds no answer says so, also after a reload.

After a reload a failed answer left no trace, or only "1 step", which looks finished.
An answer cut at the length limit, or by a lost connection, stood there as complete.
After a tool step a refusal or an empty reply left nothing at all.
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from ai_tools.base import ToolResult
from ee.falcon_ai import consumers, llm_client
from ee.falcon_ai import model_errors as texts
from ee.falcon_ai.agent import (
    CUT_OFF_NOTICE,
    DECLINED_NOTICE,
    NO_CLOSING_ANSWER_NOTICE,
)
from ee.falcon_ai.change_confirmation import has_question
from ee.falcon_ai.consumers import (
    DONE_BEFORE_NOTE,
    FAILED_REPLY_NOTE,
    UNKNOWN_BEFORE_NOTE,
)
from ee.falcon_ai.llm_client import ClaudeReplyError, FalconLLMClient, ModelStreamError
from ee.falcon_ai.model_errors import model_error_text
from ee.falcon_ai.models import Conversation
from ee.falcon_ai.serializers import MessageSerializer
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    chat_frame,
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    WRITE,
    ConnectorTool,
    FreeInput,
    Tool,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    generated,
    text,
    usage,
)
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    chat,
    redis,
    sent,
    until,
)
from ee.licensing.managed_ai import ManagedServiceError

LOOK = ("list_datasets", {})


def ends(reason, delta=None) -> list:
    """A reply with nothing but its end."""
    return [{"choices": [{"delta": delta or {}, "finish_reason": reason}]}, usage()]


async def shown(chat):  # noqa: F811
    """The errors on the page, and what a reload gives: text and error."""
    frames = [e["data"] for e in await chat.events() if e["type"] == "error"]
    told = [d.get("error") or d.get("message") for d in frames]
    replies = await chat.replies()
    reply = replies[-1] if replies else None
    return told, reply, reply and MessageSerializer().get_error(reply)


# ── BR-7: the failure stays ───────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize(
    "error",
    [RuntimeError("socket closed"), ManagedServiceError("SERVICE_ERROR", "down")],
    ids=["own-provider", "managed"],
)
@pytest.mark.parametrize("before", ["nothing", "step", "words"])
async def test_a_failed_reply_still_says_so_after_a_reload(
    chat,  # noqa: F811
    engine,
    error,
    before,
):
    chat.engine = engine
    replies = [[error]]
    if before == "step":
        replies = [calls(LOOK), [error]]
    elif before == "words":
        replies = [[text("There are")[0], error]]
    await chat.say("How many datasets are there?", *replies)

    [told], reply, kept = await shown(chat)
    assert kept == told
    assert told.startswith(model_error_text(error))
    assert reply.content == ("There are" if before == "words" else "")
    assert len(reply.tool_calls) == (before == "step")
    assert MessageSerializer().get_stopped(reply) is False
    # The next turn knows that the question was not answered, and not why.
    await chat.say("And now?", text("Two."))
    assert FAILED_REPLY_NOTE in sent(chat)
    assert told not in sent(chat)
    _, last, kept = await shown(chat)
    assert (last.content, kept) == ("Two.", None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_question_over_the_limit_keeps_the_reason(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    from types import SimpleNamespace

    chat.engine = engine
    reason = "The monthly budget is used up. An admin can raise it in Settings."
    denied = SimpleNamespace(allowed=False, reason=reason, error_code="BUDGET_PAUSED")
    monkeypatch.setattr(consumers, "check_usage", lambda *args: denied)
    await chat.say("How many datasets are there?")
    told, reply, kept = await shown(chat)
    assert told == [reason]
    assert (reply.content, kept) == ("", reason)
    assert chat.model.payloads == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_an_error_of_ours_is_kept_without_its_text(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    from ee.falcon_ai.agent import AgentLoop

    async def broken(*args, **kwargs):
        raise KeyError("internal detail")

    chat.engine = engine
    monkeypatch.setattr(AgentLoop, "_before_model_call", broken)
    monkeypatch.setattr(AgentLoop, "_drive_v2", broken)
    await chat.say("Hello")
    [told], reply, kept = await shown(chat)
    assert kept == told
    assert "internal error" in told
    assert "detail" not in json.dumps(reply.run_info)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_message_that_is_too_long_gets_one_clear_error(chat, engine):  # noqa: F811
    """The old loop sent a second, vague one, and no end."""
    chat.engine = engine
    await chat.say("word " * 120_000)
    events = await chat.events()
    told = [e["data"].get("error") for e in events if e["type"] == "error"]
    assert len(told) == 1
    assert "exceeds the configured context budget" in told[0]
    assert events[-1]["type"] == "done"
    [reply] = await chat.replies()
    # It is the text of the reply, and is not shown twice.
    assert (reply.content, MessageSerializer().get_error(reply)) == (told[0], None)


# ── EMF-2: "please try again" after something was done ───────────────────────

ADD = ("add_dataset_rows", {"rows": [{"item": "one"}]})


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("before", [0, 6], ids=["first", "seventh"])
@pytest.mark.parametrize(
    "error",
    [RuntimeError("socket closed"), ManagedServiceError("SERVICE_ERROR", "down")],
    ids=["own-provider", "managed"],
)
async def test_the_next_turn_knows_what_was_done_before_an_outage(
    chat,  # noqa: F811
    engine,
    error,
    before,
):
    """The row was added once more: the failed turn was not in the history."""
    chat.engine = engine
    looks = [("list_datasets", {"item": str(n)}) for n in range(before)]
    await chat.say("Add a row with one", calls(*looks, ADD), [error])
    assert len(chat.registry.get("add_dataset_rows").ran) == 1
    await chat.say("Please try again.", text("The row is there already."))
    request = chat.model.payloads[-1]["messages"]
    [failed] = [m["content"] for m in request if m["role"] == "assistant"]
    assert "add_dataset_rows" in failed
    assert FAILED_REPLY_NOTE in failed
    assert DONE_BEFORE_NOTE in failed
    assert request[-1]["role"] == "user"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_failure_before_any_step_speaks_of_no_step(chat, engine):  # noqa: F811
    chat.engine = engine
    await chat.say("Add a row", [RuntimeError("socket closed")])
    await chat.say("Please try again.", text("Done."))
    assert FAILED_REPLY_NOTE in sent(chat)
    assert DONE_BEFORE_NOTE not in sent(chat)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize(
    ("what", "notes"),
    [
        ("made", [DONE_BEFORE_NOTE]),
        ("timed-out", [UNKNOWN_BEFORE_NOTE]),
        ("made-and-timed-out", [DONE_BEFORE_NOTE, UNKNOWN_BEFORE_NOTE]),
        ("failed", []),
        ("only-read", []),
    ],
)
async def test_the_next_turn_hears_what_became_of_a_change(chat, engine, what, notes):  # noqa: F811
    """Of a change that had timed out it was told that it is done and stays."""
    chat.engine = engine
    create = chat.registry.get("create_dataset")
    if "timed-out" in what:
        create.timeout_seconds = 0.05
        create.answer = lambda params: time.sleep(0.4) or "{}"
    if what == "failed":
        create.answer = lambda params: ToolResult.error("The name is taken.")
    steps = {
        "made": [ADD],
        "made-and-timed-out": [ADD, MAKE],
        "only-read": [("list_datasets", {})],
    }.get(what, [MAKE])
    await chat.say("Do it", calls(*steps), [RuntimeError("socket closed")])
    await chat.say("Please try again.", text("Ok."))
    request = chat.model.payloads[-1]["messages"]
    [failed] = [m["content"] for m in request if m["role"] == "assistant"]
    assert FAILED_REPLY_NOTE in failed
    both = (DONE_BEFORE_NOTE, UNKNOWN_BEFORE_NOTE)
    assert [note for note in both if note in failed] == notes


# ── EMF-8: a cut answer says so ───────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("reason", ["length", "max_tokens"])
async def test_an_answer_cut_at_the_length_limit_says_so(chat, engine, reason):  # noqa: F811
    chat.engine = engine
    await chat.say("List all", text("One, two, th", finish=reason))
    told, reply, kept = await shown(chat)
    assert (told, kept) == ([], None)
    assert reply.content == f"One, two, th\n\n{CUT_OFF_NOTICE}"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("reason", ["content_filter", "refusal"])
async def test_an_answer_stopped_by_a_filter_says_so(chat, engine, reason):  # noqa: F811
    chat.engine = engine
    await chat.say("List all", text("One, two, th", finish=reason))
    told, reply, kept = await shown(chat)
    assert (told, kept) == ([], None)
    assert reply.content == f"One, two, th\n\n{DECLINED_NOTICE}"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_whole_answer_gets_no_notice(chat, engine):  # noqa: F811
    chat.engine = engine
    await chat.say("List all", calls(LOOK, say="Looking."), text("One, two."))
    told, reply, kept = await shown(chat)
    assert (told, kept) == ([], None)
    assert CUT_OFF_NOTICE not in reply.content


# ── EMF-13 e: no answer at all ────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize(
    ("ending", "sentence"),
    [
        (ends("refusal"), texts.DECLINED),
        (ends("content_filter"), texts.DECLINED),
        (ends("stop", {"refusal": "I can't help with that."}), texts.DECLINED),
        (ends("stop"), texts.NO_ANSWER),
        (ends("length"), texts.NO_ROOM),
    ],
    ids=["refusal", "filter", "openai-refusal", "empty", "no-room"],
)
@pytest.mark.parametrize("step", [True, False])
async def test_a_reply_without_an_answer_says_why(
    chat,  # noqa: F811
    engine,
    ending,
    sentence,
    step,
):
    chat.engine = engine
    # v2 asks again after an empty reply, without a step twice.
    await chat.say("How many?", *([calls(LOOK)] if step else []), *[ending] * 3)
    told, reply, kept = await shown(chat)
    assert told == [sentence]
    assert kept == sentence
    assert reply.content == ""
    assert len(reply.tool_calls) == step


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_question_to_the_person_is_an_answer(chat, engine):  # noqa: F811
    chat.engine = engine
    await chat.say(
        "Delete the refunds dataset", calls(("delete_dataset", {"item": "refunds"}))
    )
    told, reply, kept = await shown(chat)
    assert (told, kept) == ([], None)
    assert reply.content


# ── CV-1: no answer behind something that was done ────────────────────────────

MAKE = ("create_dataset", {"item": "refunds"})
DRAW = ("render_widget", {"item": "w1"})
SAID = "I've created the dataset refunds for you."


def notice_behind(words: str) -> str:
    return (
        f"{words}\n\n{NO_CLOSING_ANSWER_NOTICE}" if words else NO_CLOSING_ANSWER_NOTICE
    )


async def expect_no_invitation_to_repeat(chat, words=""):  # noqa: F811
    """ "Please ask again" would order the same change a second time."""
    events = await chat.events()
    assert [e for e in events if e["type"] == "error"] == []
    reply = (await chat.replies())[-1]
    assert reply.content == notice_behind(words)
    assert "again" not in NO_CLOSING_ANSWER_NOTICE
    assert MessageSerializer().get_error(reply) is None
    assert MessageSerializer().get_stopped(reply) is False
    # The open page shows what a reload shows.
    deltas = [e["data"]["delta"] for e in events if e["type"] == "text_delta"]
    assert "".join(deltas) == reply.content
    assert events[-1]["type"] == "done"
    return reply


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("words", [SAID, ""], ids=["words", "silent"])
@pytest.mark.parametrize(
    "ending",
    [ends("stop"), ends("refusal"), ends("stop", {"refusal": "No."})],
    ids=["empty", "refusal", "openai-refusal"],
)
async def test_a_change_without_a_closing_answer_is_no_error(
    chat,  # noqa: F811
    engine,
    ending,
    words,
):
    chat.engine = engine
    await chat.say("Create refunds", calls(MAKE, say=words), *[ending] * 3)
    reply = await expect_no_invitation_to_repeat(chat, words)
    assert len(chat.registry.get("create_dataset").ran) == 1
    assert reply.completion_card
    # Nor does the next turn read that something went wrong.
    await chat.say("And now?", text("Two."))
    assert FAILED_REPLY_NOTE not in sent(chat)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize(
    ("ending", "notice"),
    [
        (ends("stop"), NO_CLOSING_ANSWER_NOTICE),
        (ends("refusal"), DECLINED_NOTICE),
        (ends("stop", {"refusal": "No."}), DECLINED_NOTICE),
        (ends("length"), CUT_OFF_NOTICE),
    ],
    ids=["empty", "refusal", "openai-refusal", "no-room"],
)
async def test_words_before_an_empty_end_are_no_error_and_do_not_look_finished(
    chat,  # noqa: F811
    engine,
    ending,
    notice,
):
    chat.engine = engine
    await chat.say("How many?", calls(LOOK, say="Let me look."), *[ending] * 3)
    told, reply, kept = await shown(chat)
    assert (told, kept) == ([], None)
    assert reply.content == f"Let me look.\n\n{notice}"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_no_room_for_an_answer_behind_a_change_is_no_error(chat, engine):  # noqa: F811
    chat.engine = engine
    await chat.say("Create refunds", calls(MAKE), *[ends("length")] * 3)
    await expect_no_invitation_to_repeat(chat)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_deletion_after_a_yes_without_an_answer_is_no_error(chat, engine):  # noqa: F811
    """It has neither a card nor a word that would show that it was done."""
    chat.engine = engine
    gone = calls(("delete_dataset", {"item": "refunds"}))
    await chat.say("Delete the refunds dataset", gone)
    await chat.events()
    await chat.say("yes", gone, *[ends("stop")] * 3)
    await expect_no_invitation_to_repeat(chat)
    assert len(chat.registry.get("delete_dataset").ran) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_drawn_widget_without_an_answer_is_no_error(chat, engine):  # noqa: F811
    chat.engine = engine
    socket, consumer = chat.first
    chat.model.replies.extend([calls(DRAW), *[ends("stop")] * 3])
    frame = {**chat_frame(chat.row), "message": "Draw it"}
    consumer._agent_task = None
    await socket.send_json_to({**frame, "context": {"page": "imagine"}})
    await until(lambda: asyncio.sleep(0, consumer._agent_task))
    await asyncio.wait([consumer._agent_task], timeout=60)
    await expect_no_invitation_to_repeat(chat)
    assert len(chat.registry.get("render_widget").ran) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("kind", ["connector", "timed out"])
async def test_a_change_that_may_have_been_made_is_not_asked_for_again(
    chat,  # noqa: F811
    engine,
    kind,
):
    chat.engine = engine
    wanted = MAKE
    if kind == "connector":
        wanted = ("desk_close_ticket", {"item": "1"})
        chat.connectors[:] = [ConnectorTool("desk_close_ticket", annotations=WRITE)]
    else:
        made = chat.registry.get("create_dataset")
        made.timeout_seconds = 0.05
        made.answer = lambda params: time.sleep(0.5) or "{}"
    await chat.say("Please do it", calls(wanted), *[ends("stop")] * 3)
    if (row := await Conversation._base_manager.aget(pk=chat.row.pk)) and has_question(
        row.metadata
    ):
        await chat.events()
        await chat.say("yes", calls(wanted), *[ends("stop")] * 3)
    await expect_no_invitation_to_repeat(chat)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("kind", ["failed", "dry run"])
async def test_a_change_that_was_not_made_can_be_asked_for_again(chat, engine, kind):  # noqa: F811
    chat.engine = engine
    wanted = ("update_dataset", {"item": "refunds"})
    tool = Tool("update_dataset", "{}", "datasets", annotations=WRITE)
    tool.generated = generated("PATCH")
    if kind == "failed":
        tool.answer = ToolResult.not_found("Dataset", "refunds")
    else:
        tool.input_model = FreeInput
        schema = {"properties": {"dry_run": {"type": "boolean"}}}
        tool.generated.input_schema = schema
        wanted = ("update_dataset", {"item": "refunds", "dry_run": True})
    chat.registry._tools["update_dataset"] = tool
    await chat.say("Rename it", calls(wanted), *[ends("stop")] * 3)
    told, _, kept = await shown(chat)
    assert (told, kept) == ([texts.NO_ANSWER], texts.NO_ANSWER)


# ── EMF-8 a: the connection is lost in the middle ─────────────────────────────

WORD = {"choices": [{"delta": {"content": "Two"}, "finish_reason": None}]}
END = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
CLAUDE_WORD = {
    "type": "content_block_delta",
    "delta": {"type": "text_delta", "text": "Two"},
}
CLAUDE_END = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
CLAUDE_ERROR = {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}


async def read(monkeypatch, provider, lines, whole=True, many=False, reasons=None):
    bodies = [
        "".join(
            f"data: {line if isinstance(line, str) else json.dumps(line)}\n\n"
            for line in reply
        )
        for reply in (lines if many else [lines])
    ]
    monkeypatch.setattr(
        llm_client,
        "_model_client_options",
        lambda: {
            "transport": httpx.MockTransport(
                lambda _: httpx.Response(200, text=bodies.pop(0))
            )
        },
    )
    client = FalconLLMClient(
        provider=provider, model="m", api_key="k", api_url="https://m.example.com"
    )
    client.needs_whole_replies = whole
    said = ""
    async for chunk in client.stream_with_retry([{"role": "user", "content": "?"}]):
        for choice in chunk.get("choices") or []:
            said += (choice.get("delta") or {}).get("content") or ""
            if reasons is not None and choice.get("finish_reason"):
                reasons.append(choice["finish_reason"])
    return said


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "lines", "error", "told"),
    [
        ("openai", [WORD], httpx.RemoteProtocolError, texts.BROKE_OFF),
        (
            "openai",
            [WORD, {"error": {"code": 429, "message": "x"}}, "[DONE]"],
            ModelStreamError,
            texts.BUSY,
        ),
        (
            "openai",
            [WORD, {"error": {"message": "upstream closed"}}],
            ModelStreamError,
            texts.BROKE_OFF,
        ),
        ("anthropic", [CLAUDE_WORD], ClaudeReplyError, texts.BROKE_OFF),
        ("anthropic", [CLAUDE_WORD, CLAUDE_ERROR], ClaudeReplyError, texts.BUSY),
    ],
)
async def test_half_a_reply_is_an_error(monkeypatch, provider, lines, error, told):
    with pytest.raises(error) as caught:
        await read(monkeypatch, provider, lines)
    assert model_error_text(caught.value) == told


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "lines"),
    [
        ("openai", [WORD, END, "[DONE]"]),
        ("openai", [WORD, END]),
        ("openai", [WORD, "[DONE]"]),
        ("anthropic", [CLAUDE_WORD, CLAUDE_END]),
    ],
)
async def test_every_way_to_end_a_reply_is_taken(monkeypatch, provider, lines):
    assert await read(monkeypatch, provider, lines) == "Two"


@pytest.mark.asyncio
async def test_a_busy_claude_is_asked_again_as_before(monkeypatch):
    monkeypatch.setattr(llm_client.asyncio, "sleep", AsyncMock())
    bodies = [[CLAUDE_ERROR], [CLAUDE_WORD, CLAUDE_END]]
    assert await read(monkeypatch, "anthropic", bodies, many=True) == "Two"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("whole", "ends_as"), [(True, "refusal"), (False, "stop")], ids=["chat", "eval"]
)
async def test_a_refusal_of_claude_is_known_in_a_chat(monkeypatch, whole, ends_as):
    refusal = {"type": "message_delta", "delta": {"stop_reason": "refusal"}}
    reasons = []
    await read(monkeypatch, "anthropic", [refusal], whole=whole, reasons=reasons)
    assert reasons == [ends_as]


@pytest.mark.asyncio
@pytest.mark.parametrize("whole", [True, False])
async def test_half_a_reply_of_bedrock(monkeypatch, whole):
    def client(_):
        body = [{"chunk": {"bytes": json.dumps(CLAUDE_WORD)}}]
        made = MagicMock()
        made.invoke_model_with_response_stream.return_value = {"body": body}
        return made

    monkeypatch.setattr(FalconLLMClient, "_bedrock_client", client)
    model = FalconLLMClient(provider="bedrock", model="us.anthropic.claude-opus-5-6")
    model.needs_whole_replies = whole
    said = []

    async def ask():
        async for chunk in model.stream_with_retry([{"role": "user", "content": "?"}]):
            said.append(chunk["choices"][0]["delta"].get("content"))

    if whole:
        with pytest.raises(ClaudeReplyError):
            await ask()
    else:
        await ask()
    assert said == ["Two"]


@pytest.mark.asyncio
async def test_evaluations_read_as_before(monkeypatch):
    assert await read(monkeypatch, "openai", [WORD], whole=False) == "Two"
