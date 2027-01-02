"""A Stop keeps what was on the screen, tells the next turn, and books the call.

Over the real chat socket, on today's loop and on v2. The model is scripted.
"""

from __future__ import annotations

import asyncio

import pytest

from ee.falcon_ai import consumers
from ee.falcon_ai.consumers import STOPPED_REPLY_NOTE
from ee.falcon_ai.serializers import MessageSerializer
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    HANG,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    text,
)
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    chat,
    redis,
    sent,
    until,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]

ESSAY = "Rivers shape the land. "
# The fixtures of the chat put a stand-in in its place.
_REAL_BOOKING = consumers.FalconAIConsumer._emit_chat_usage


async def stop_at_hang(chat, message, *replies):  # noqa: F811
    """Ask, and press Stop once the model has fallen silent."""
    task = await chat.start(message, *replies)
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    assert task.done()


@BOTH
async def test_a_stop_keeps_the_text_that_was_on_the_screen(chat, engine):  # noqa: F811
    chat.engine = engine
    await stop_at_hang(chat, "Write an essay", [text(ESSAY)[0], HANG])
    [reply] = await chat.replies()
    assert reply.content == ESSAY
    assert reply.run_info["outcome"] == "stopped"
    assert MessageSerializer().get_stopped(reply) is True
    # The next turn reads the text, and that nobody wants the rest of it.
    await chat.say("What was my topic?", text("Rivers."))
    assert ESSAY.strip() in sent(chat)
    assert STOPPED_REPLY_NOTE in sent(chat)
    _, answer = await chat.replies()
    assert MessageSerializer().get_stopped(answer) is False
    # The note is for the model: the person never sees it.
    assert STOPPED_REPLY_NOTE not in reply.content


@BOTH
async def test_a_stop_keeps_the_text_of_every_step(chat, engine):  # noqa: F811
    chat.engine = engine
    await stop_at_hang(
        chat,
        "Read my datasets",
        calls(("list_datasets", {}), say="Looking."),
        [text("There are")[0], HANG],
    )
    [reply] = await chat.replies()
    assert reply.content.startswith("Looking.")
    assert reply.content.endswith("There are")
    assert [call["tool_name"] for call in reply.tool_calls] == ["list_datasets"]


@BOTH
async def test_a_stop_before_the_first_word_is_known_to_the_next_turn(chat, engine):  # noqa: F811
    chat.engine = engine
    await stop_at_hang(chat, "Write an essay", [HANG])
    [reply] = await chat.replies()
    assert (reply.content, MessageSerializer().get_stopped(reply)) == ("", True)
    await chat.say("How many datasets are there?", text("Two."))
    asked = chat.model.payloads[-1]["messages"]
    said = [(m["role"], m["content"]) for m in asked if m["role"] != "system"]
    assert said[0] == ("user", "Write an essay")
    assert said[1] == ("assistant", STOPPED_REPLY_NOTE)
    assert said[-1] == ("user", "How many datasets are there?")


@BOTH
async def test_a_finished_reply_whose_title_was_stopped_is_finished(
    chat,  # noqa: F811
    engine,
):
    from ee.falcon_ai.models import Conversation

    chat.engine = engine
    await Conversation._base_manager.filter(pk=chat.row.pk).aupdate(
        title="New conversation"
    )
    await stop_at_hang(chat, "Hello", text("Hello! How can I help?"), [HANG])
    [reply] = await chat.replies()
    assert reply.content == "Hello! How can I help?"
    assert MessageSerializer().get_stopped(reply) is False


@BOTH
async def test_a_stopped_call_without_a_report_is_booked_by_estimate(
    chat,  # noqa: F811
    engine,
):
    chat.engine = engine
    await stop_at_hang(chat, "Write an essay", [text(ESSAY * 20)[0], HANG])
    [reply] = await chat.replies()
    request = chat.model.payloads[0]
    size = len(str(request["messages"])) + len(str(request["tools"]))
    assert size / 8 < reply.input_tokens < size / 5
    assert reply.output_tokens == int(len(ESSAY * 20) / 6)
    await until(lambda: asyncio.sleep(0, chat.harness.billed.call_count == 1))


@BOTH
async def test_what_the_provider_reported_is_not_estimated(chat, engine):  # noqa: F811
    chat.engine = engine
    first = {"choices": [], "usage": {"prompt_tokens": 4321, "completion_tokens": 900}}
    await stop_at_hang(chat, "Write an essay", [text(ESSAY)[0], first, HANG])
    [reply] = await chat.replies()
    assert (reply.input_tokens, reply.output_tokens) == (4321, 900)


def test_the_stopped_call_is_added_to_what_the_gateway_has_priced(monkeypatch):
    from types import SimpleNamespace

    booked = []
    monkeypatch.setattr(consumers, "emit", booked.append)
    monkeypatch.setattr(
        consumers.BillingConfig,
        "get",
        lambda: SimpleNamespace(calculate_ai_credits=lambda cost: cost),
    )
    consumer = consumers.FalconAIConsumer()
    consumer.organization_id, consumer.workspace = "org", None
    args = (30_000, 600, "gpt-4o-mini", "chat", 0.25)
    consumer._emit_chat_usage(*args)
    consumer._emit_chat_usage(*args, unpriced_tokens=(10_000, 300), estimated=True)
    consumer._emit_chat_usage(10_000, 300, "gpt-4o-mini", "chat", 0)
    before, after, alone = (event.amount for event in booked)
    # The gateway knows the price of a model that our catalogue does not, and it can be a
    # low one.
    unknown = (30_000, 600, "model-nobody-knows", "chat", 0.25)
    consumer._emit_chat_usage(*unknown, unpriced_tokens=(10_000, 300))
    assert booked[-1].amount == pytest.approx(0.25 + 0.00112)
    assert before == 0.25
    assert alone > 0
    assert after == pytest.approx(before + alone)
    assert booked[1].properties["usage_estimated"] is True
    assert "usage_estimated" not in booked[0].properties


# Recorded calls of falcon_ai: characters of the texts and of the tool schemas, tokens
# the provider counted in the request, how many of them came from its cache, characters
# and tokens of the answer, tokens of its thinking. The last ones are made up: the most
# characters per token that were recorded, all of it cached, and a short answer.
RECORDED = [
    (121_262, 64_356, 52_641, 0, 494, 203, 206),
    (19_406, 61_169, 15_831, 14_308, 727, 313, 162),
    (30_000, 60_000, 15_900, 15_900, 1_000, 205, 0),
    (30_000, 60_000, 15_900, 15_900, 40, 9, 0),
]


@pytest.mark.parametrize("part", [0.02, 0.5, 1.0], ids=["start", "half", "end"])
@pytest.mark.parametrize("earlier", [0, 0.02], ids=["first-call", "later-call"])
@pytest.mark.parametrize("recorded", RECORDED)
def test_a_stop_never_costs_more_than_the_whole_answer(
    monkeypatch, recorded, earlier, part
):
    """It did, three and a half times as much: the whole request was booked at the full
    price, of which the provider had read most from its cache."""
    from types import SimpleNamespace

    from ee.falcon_ai.agent import AgentLoop
    from ee.falcon_ai.context_manager import ContextManager

    texts, schemas, read, cached, answer, written, thought = recorded
    booked = []
    monkeypatch.setattr(consumers, "emit", booked.append)
    monkeypatch.setattr(
        consumers.BillingConfig,
        "get",
        lambda: SimpleNamespace(calculate_ai_credits=lambda cost: cost),
    )
    consumer = consumers.FalconAIConsumer()
    consumer.organization_id, consumer.workspace = "org", None
    # The gateway's price of the whole answer.
    fresh, from_cache, out = 1.5e-6, 0.15e-6, 7.5e-6
    whole = (read - cached) * fresh + cached * from_cache + (written + thought) * out

    loop = AgentLoop.__new__(AgentLoop)
    loop.context_manager = ContextManager()
    loop.llm_client = SimpleNamespace(_gateway_cost=earlier)
    loop.total_input_tokens = loop.total_output_tokens = 0
    turn = SimpleNamespace(
        full_content="",
        system_prompt_override=None,
        messages=[{"role": "user", "content": "x" * texts}],
        openai_tools=[{"type": "function", "function": "x" * (schemas - 46)}],
    )
    loop._keep_stopped_reply(turn, "x" * int(answer * part), {}, (0, 0), earlier)
    reply = {
        "id": "r1",
        "input_tokens": loop.total_input_tokens,
        "output_tokens": loop.total_output_tokens,
        "model_used": "gemini-3.7-flash",
    }
    asyncio.run(_booked(consumer, reply, loop))

    [event] = booked
    assert 0 < event.amount - earlier <= whole
    assert event.properties["usage_estimated"] is True


async def _booked(consumer, reply, loop):
    await consumer._emit_turn_usage(reply, "chat", loop)


# What was known of the second recorded call when the Stop came, and what it is booked at
# in dollars for a million such calls. The whole answer of 475 tokens costs 7,993 through
# the gateway: of the 15,831 tokens that were read, 14,308 came from the cache. On the
# operator's own model the price is the one of our catalogue, which knows no cache.
KNOWN, UNKNOWN = "gemini-3.7-flash", "model-nobody-knows"
THROUGH_GATEWAY = [
    # model, usage reported, cached tokens named, price reported -> booked
    (KNOWN, False, None, False, 2_920),  # nothing: all of it is an estimate
    (KNOWN, True, 14_308, False, 7_993),  # the whole answer: it was 27,309
    (KNOWN, True, None, False, 5_937),  # nobody said that the input was fresh
    (KNOWN, False, None, True, 7_993),
    (KNOWN, True, 14_308, True, 7_993),
    (UNKNOWN, False, None, False, 183),  # the gateway knows its price, we do not
    (UNKNOWN, True, 14_308, False, 486),
    (UNKNOWN, True, 14_308, True, 7_993),
]
ON_AN_OWN_MODEL = [
    # model, usage reported -> booked, and what the whole answer costs
    (KNOWN, False, 2_920, 27_309),
    (KNOWN, True, 27_309, 27_309),
    (UNKNOWN, False, 8_525, 86_280),
    (UNKNOWN, True, 86_280, 86_280),
]


def _price_of_a_stop(monkeypatch, *, gateway, model, call, usage, cached, price):
    """Dollars for a million turns that were stopped in their last of ``call`` calls."""
    from types import SimpleNamespace

    from ee.falcon_ai.agent import AgentLoop
    from ee.falcon_ai.context_manager import ContextManager

    texts, schemas, read, _, answer, written, thought = RECORDED[1]
    booked = []
    monkeypatch.setattr(consumers, "emit", booked.append)
    monkeypatch.setattr(
        consumers.BillingConfig,
        "get",
        lambda: SimpleNamespace(calculate_ai_credits=lambda cost: cost * 1_000_000),
    )
    consumer = consumers.FalconAIConsumer()
    consumer.organization_id, consumer.workspace = "org", None
    loop = AgentLoop.__new__(AgentLoop)
    loop.context_manager = ContextManager()
    loop.llm_client = SimpleNamespace(_gateway_cost=0, names_price=gateway)
    loop.total_input_tokens = loop.total_output_tokens = 0
    for _ in range(call - 1):
        loop._count_usage({"usage": {"prompt_tokens": 9_000, "completion_tokens": 50}})
        loop.llm_client._gateway_cost += 0.02 if gateway else 0
    counted = (loop.total_input_tokens, loop.total_output_tokens)
    cost, loop._cached_input = loop.llm_client._gateway_cost, None
    if usage:
        report = {"prompt_tokens": read, "completion_tokens": written + thought}
        if cached is not None:
            report["prompt_tokens_details"] = {"cached_tokens": cached}
        loop._count_usage({"usage": report})
    if price:
        loop.llm_client._gateway_cost += 0.0079932
    turn = SimpleNamespace(
        full_content="",
        system_prompt_override=None,
        messages=[{"role": "user", "content": "x" * texts}],
        openai_tools=[{"type": "function", "function": "x" * (schemas - 46)}],
    )
    loop._keep_stopped_reply(turn, "x" * answer, {}, counted, cost)
    reply = {
        "id": "r1",
        "input_tokens": loop.total_input_tokens,
        "output_tokens": loop.total_output_tokens,
        "model_used": model,
    }
    asyncio.run(_booked(consumer, reply, loop))
    return booked[0].amount


@pytest.mark.parametrize("call", [1, 2, 3])
@pytest.mark.parametrize(
    ("model", "usage", "cached", "price", "booked"), THROUGH_GATEWAY
)
def test_the_price_of_a_stop_through_the_gateway(
    monkeypatch, call, model, usage, cached, price, booked
):
    amount = _price_of_a_stop(
        monkeypatch,
        gateway=True,
        model=model,
        call=call,
        usage=usage,
        cached=cached,
        price=price,
    )
    this_call = amount - 20_000 * (call - 1)
    assert this_call == pytest.approx(booked, abs=1.5)
    assert this_call <= 7_993.3  # what the whole answer costs


@pytest.mark.parametrize("call", [1, 2, 3])
@pytest.mark.parametrize(("model", "usage", "booked", "whole"), ON_AN_OWN_MODEL)
def test_the_price_of_a_stop_on_an_own_model(
    monkeypatch, call, model, usage, booked, whole
):
    amount = _price_of_a_stop(
        monkeypatch,
        gateway=False,
        model=model,
        call=call,
        usage=usage,
        cached=14_308 if usage else None,
        price=False,
    )
    earlier = {KNOWN: 9_000 * 1.5 + 50 * 7.5, UNKNOWN: 9_000 * 5 + 50 * 15}[model]
    this_call = amount - earlier * (call - 1)
    assert this_call == pytest.approx(booked, abs=1.5)
    assert this_call <= whole + 1


@BOTH
async def test_a_stop_after_a_second_try_costs_one_answer(chat, engine, monkeypatch):  # noqa: F811
    """A gateway that tells the input early, for the try that broke off as well."""
    from types import SimpleNamespace

    from ee.falcon_ai import consumers as module

    chat.engine = engine
    booked = []
    monkeypatch.setattr(consumers, "emit", booked.append)
    monkeypatch.setattr(
        consumers.BillingConfig,
        "get",
        lambda: SimpleNamespace(calculate_ai_credits=lambda cost: cost),
    )
    monkeypatch.setattr(consumers.FalconAIConsumer, "_emit_chat_usage", _REAL_BOOKING)
    monkeypatch.setattr(module, "CHAT_SILENCE_LIMITS", (30.0, 0.3))
    _, _, read, cached, *_ = RECORDED[1]
    usage = {
        "prompt_tokens": read,
        "completion_tokens": 1,
        "prompt_tokens_details": {"cached_tokens": cached},
    }
    begun = {**text(ESSAY)[0], "model": KNOWN, "usage": usage}
    stream, tries = chat.model.stream, []

    async def twice(payload, *args, **kwargs):
        tries.append(payload)
        if len(tries) == 2:
            monkeypatch.setattr(module, "CHAT_SILENCE_LIMITS", (30.0, 30.0))
            chat.first[1]._agent_task._run_agent_loop.llm_client.silence_limits = (
                30.0,
                30.0,
            )
        async for chunk in stream(payload, *args, **kwargs):
            yield chunk

    monkeypatch.setattr(chat.model, "stream", twice)
    task = await chat.start("Write an essay", [begun, HANG], [begun, HANG])
    await until(lambda: asyncio.sleep(0, len(tries) == 2))
    await asyncio.sleep(0.2)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    [reply] = await chat.replies()
    assert reply.input_tokens == read
    await until(lambda: asyncio.sleep(0, bool(booked)))
    assert 0 < float(booked[0].amount) <= 0.0079932


class _Late:
    """A piece of a reply that comes a moment after the one before it."""

    def __init__(self, chunk):
        self.chunk = chunk


@BOTH
@pytest.mark.parametrize("step", ["first-call", "second-call"])
@pytest.mark.parametrize("bill", ["late", "without-price", "never"])
async def test_a_stop_behind_the_last_word_costs_what_the_answer_costs(
    chat,  # noqa: F811
    engine,
    monkeypatch,
    step,
    bill,
):
    """The gateway sends usage and price in a frame behind the answer. A Stop in that
    moment was booked at 3.4 times the price of the whole answer."""
    from types import SimpleNamespace

    from ee.falcon_ai import agent

    chat.engine = engine
    booked = []
    monkeypatch.setattr(consumers, "emit", booked.append)
    monkeypatch.setattr(
        consumers.BillingConfig,
        "get",
        lambda: SimpleNamespace(calculate_ai_credits=lambda cost: cost),
    )
    monkeypatch.setattr(consumers.FalconAIConsumer, "_emit_chat_usage", _REAL_BOOKING)
    monkeypatch.setattr(agent, "BILL_WAIT_SECONDS", 5 if bill == "late" else 0.2)
    stream = chat.model.stream

    async def with_late_pieces(payload, *args, **kwargs):
        async for chunk in stream(payload, *args, **kwargs):
            if isinstance(chunk, _Late):
                chat.model.waiting.set()
                await asyncio.sleep(0.5)
                chunk = chunk.chunk
            yield chunk

    monkeypatch.setattr(chat.model, "stream", with_late_pieces)
    _, _, read, cached, length, written, thought = RECORDED[1]
    usage = {
        "prompt_tokens": read,
        "completion_tokens": written + thought,
        "prompt_tokens_details": {"cached_tokens": cached},
    }
    frame = {"choices": [], "usage": usage, "agentcc_metadata": {"cost": 0.0079932}}
    answer = [{**c, "model": KNOWN} for c in text("a" * length)[:-1]]
    end = {
        "late": [_Late(frame)],
        "without-price": [{"choices": [], "usage": usage}, HANG],
        "never": [HANG],
    }[bill]
    earlier = []
    if step == "second-call":
        look = calls(("list_datasets", {}))[:-1]
        earlier = [[*look, {**frame, "agentcc_metadata": {"cost": 0.01}}]]
    await stop_at_hang(chat, "Write an essay", *earlier, [*answer, *end])
    [reply] = await chat.replies()
    assert reply.content.endswith("a" * length)
    await until(lambda: asyncio.sleep(0, bool(booked)))
    this_call = float(booked[0].amount) - 0.01 * len(earlier)
    assert 0 < this_call <= 0.0079932 + 1e-9
    if bill == "late":
        assert this_call == pytest.approx(0.0079932)
        tokens = (read, written + thought)
        assert (reply.input_tokens, reply.output_tokens) == (
            tokens if not earlier else (2 * read, 2 * (written + thought))
        )
        assert "usage_estimated" not in booked[0].properties
    if bill == "without-price":
        assert this_call == pytest.approx(0.0079932, abs=3e-6)


def test_what_the_provider_counted_of_a_stopped_call_keeps_its_price(monkeypatch):
    """Claude names the input with the first event. Nothing of that is an estimate."""
    from types import SimpleNamespace

    booked = []
    monkeypatch.setattr(consumers, "emit", booked.append)
    monkeypatch.setattr(
        consumers.BillingConfig,
        "get",
        lambda: SimpleNamespace(calculate_ai_credits=lambda cost: cost),
    )
    consumer = consumers.FalconAIConsumer()
    consumer.organization_id, consumer.workspace = "org", None
    for model in ("gpt-4o-mini", "model-nobody-knows"):
        args = (30_000, 600, model, "chat", 0)
        for more in ({}, {"estimated": True}, {"cheap_input": 10_000}):
            consumer._emit_chat_usage(*args, unpriced_tokens=(10_000, 600), **more)
        plain, counted, guessed = (event.amount for event in booked[-3:])
        assert plain == counted > guessed > plain / 2


# ── Two tabs ──────────────────────────────────────────────────────────────────


async def stops_heard(chat, by):  # noqa: F811
    """The chats a tab was told of, after every frame has arrived."""
    frames = []

    async def told():
        frames.extend(await chat.events(by))
        return "stopped" in [e["type"] for e in frames]

    await until(told)
    await asyncio.sleep(0.3)  # Time for a second one.
    frames += await chat.events(by)
    return [e["data"]["conversation_id"] for e in frames if e["type"] == "stopped"]


@BOTH
@pytest.mark.parametrize("worker", ["same", "other"])
async def test_a_stop_in_another_tab_reaches_the_tab_that_asked(
    chat,  # noqa: F811
    engine,
    worker,
    monkeypatch,
):
    chat.engine = engine
    if worker == "other":
        # A worker knows only its own runs; the Stop goes through Redis.
        monkeypatch.setattr(consumers, "_ACTIVE_CONVERSATION_RUNS", {})
    second = await chat.connect()
    task = await chat.start("Write an essay", [text(ESSAY)[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    if worker == "other":
        consumers._ACTIVE_CONVERSATION_RUNS.clear()
    frame = {"type": "stop", "conversation_id": str(chat.row.pk)}
    await second[0].send_json_to(frame)
    await asyncio.wait([task], timeout=60)
    assert task.done()
    here = [str(chat.row.pk)]
    # Each tab once.
    assert await stops_heard(chat, chat.first) == here
    assert await stops_heard(chat, second) == here
    await second[0].disconnect()


@BOTH
async def test_a_stop_in_the_tab_that_asked_is_answered_once(chat, engine):  # noqa: F811
    chat.engine = engine
    await stop_at_hang(chat, "Write an essay", [text(ESSAY)[0], HANG])
    assert await stops_heard(chat, chat.first) == [str(chat.row.pk)]


@BOTH
async def test_a_stop_of_an_older_run_of_the_same_tab_is_answered_once(chat, engine):  # noqa: F811
    """Two chats run on one socket; the Stop is for the one that started first."""
    chat.engine = engine
    task = await chat.start("Write an essay", [text(ESSAY)[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    chat.first[1]._agent_task = None
    await chat.first[0].send_json_to(
        {"type": "stop", "conversation_id": str(chat.row.pk)}
    )
    await asyncio.wait([task], timeout=60)
    assert await stops_heard(chat, chat.first) == [str(chat.row.pk)]


# ── A Stop at another moment ──────────────────────────────────────────────────


@BOTH
async def test_a_stop_before_the_run_has_its_agent_is_kept(chat, engine, monkeypatch):  # noqa: F811
    """It waits behind the message while files and links are read, and comes at once."""
    chat.engine = engine
    here = asyncio.Event()
    consumer = chat.first[1]
    read = consumer._get_conversation_and_history

    async def slow(*args, **kwargs):
        here.set()
        await asyncio.sleep(0.3)
        return await read(*args, **kwargs)

    monkeypatch.setattr(consumer, "_get_conversation_and_history", slow)
    task = await chat.start("Write an essay")
    await asyncio.wait_for(here.wait(), 60)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    [reply] = await chat.replies()
    assert (reply.content, MessageSerializer().get_stopped(reply)) == ("", True)
    assert chat.model.payloads == []
    assert chat.harness.billed.call_count == 0


@BOTH
async def test_a_stop_while_a_failure_is_saved_is_still_told(chat, engine, monkeypatch):  # noqa: F811
    from ee.licensing.managed_ai import ManagedServiceError

    chat.engine = engine
    billing = asyncio.Event()

    async def slow_bill(consumer, *args):
        billing.set()
        await asyncio.sleep(0.5)

    monkeypatch.setattr(consumers.FalconAIConsumer, "_emit_turn_usage", slow_bill)
    second = await chat.connect()
    task = await chat.start(
        "Read my datasets",
        calls(("list_datasets", {})),
        [ManagedServiceError("SERVICE_ERROR", "down")],
    )
    await asyncio.wait_for(billing.wait(), 60)
    await second[0].send_json_to({"type": "stop", "conversation_id": str(chat.row.pk)})
    await asyncio.wait([task], timeout=60)
    assert await stops_heard(chat, chat.first) == [str(chat.row.pk)]
    [reply] = await until(chat.replies)
    assert MessageSerializer().get_error(reply)
    await second[0].disconnect()


@BOTH
async def test_a_stop_of_the_title_says_that_the_answer_is_complete(chat, engine):  # noqa: F811
    from ee.falcon_ai.models import Conversation

    chat.engine = engine
    await Conversation._base_manager.filter(pk=chat.row.pk).aupdate(
        title="New conversation"
    )
    await stop_at_hang(chat, "Hello", text("Hello!"), [HANG])
    await asyncio.sleep(0.2)
    [stopped] = [e for e in await chat.events() if e["type"] == "stopped"]
    assert stopped["data"]["finished"] is True


@BOTH
async def test_a_stop_while_the_whole_answer_is_booked_says_so(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    """The page wrote "This answer isn't finished" under it."""
    chat.engine = engine
    billing = asyncio.Event()

    async def slow_bill(consumer, *args):
        billing.set()
        await asyncio.sleep(0.5)

    monkeypatch.setattr(consumers.FalconAIConsumer, "_emit_turn_usage", slow_bill)
    second = await chat.connect()
    task = await chat.start("Hello", text("Hello! The whole answer."))
    await asyncio.wait_for(billing.wait(), 60)
    await second[0].send_json_to({"type": "stop", "conversation_id": str(chat.row.pk)})
    await asyncio.wait([task], timeout=60)
    await asyncio.sleep(0.3)
    for tab in (chat.first, second):
        [stopped] = [e for e in await chat.events(tab) if e["type"] == "stopped"]
        assert stopped["data"]["finished"] is True
    [reply] = await chat.replies()
    assert reply.content == "Hello! The whole answer."
    assert MessageSerializer().get_stopped(reply) is False
    await second[0].disconnect()


# ── A tab that follows ────────────────────────────────────────────────────────


async def follow(chat, tab):  # noqa: F811
    await tab[0].send_json_to(
        {"type": "reconnect", "conversation_id": str(chat.row.pk)}
    )


@BOTH
async def test_a_tab_follows_one_run_after_another(chat, engine):  # noqa: F811
    """Every run counts its frames from one. The tab kept the count of the first, and
    heard nothing of a shorter second one, not even its end."""
    chat.engine = engine
    tab = await chat.connect()
    go = [asyncio.Event(), asyncio.Event()]
    replies = [["a "] * 30, ["b "] * 3]

    async def stream(payload, *args, **kwargs):
        nonlocal turn
        mine, turn = turn, turn + 1
        yield text(replies[mine][0])[0]
        began[mine].set()
        await go[mine].wait()
        for chunk in text(*replies[mine][1:]):
            yield chunk

    turn, began = 0, [asyncio.Event(), asyncio.Event()]
    chat.model.stream = stream
    for number, word in enumerate("ab"):
        task = await chat.start("Go on")
        await asyncio.wait_for(began[number].wait(), 60)
        await follow(chat, tab)
        await asyncio.sleep(0.3)
        go[number].set()
        await asyncio.wait([task], timeout=60)
        await asyncio.sleep(0.3)
        frames = await chat.events(tab)
        said = "".join(e["data"]["delta"] for e in frames if e["type"] == "text_delta")
        assert said == "".join(replies[number]), word
        assert frames[-1]["type"] == "done"
        status = next(e for e in frames if e["type"] == "reconnect_status")
        assert status["data"]["conversation_id"] == str(chat.row.pk)
    await tab[0].disconnect()


@BOTH
async def test_a_tab_that_followed_one_run_is_not_sent_the_next(chat, engine):  # noqa: F811
    """One page can have two connections: the next answer was written twice."""
    chat.engine = engine
    tab = await chat.connect()
    task = await chat.start("Hello", [text("Hi")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    await follow(chat, tab)
    await asyncio.sleep(0.3)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    assert await stops_heard(chat, tab) == [str(chat.row.pk)]
    await chat.say("And now?", text("Two."))
    await asyncio.sleep(0.3)
    assert await chat.events(tab) == []
    await tab[0].disconnect()


@BOTH
async def test_a_tab_that_comes_back_after_a_stop_is_told(chat, engine):  # noqa: F811
    chat.engine = engine
    await stop_at_hang(chat, "Write an essay", [text(ESSAY)[0], HANG])
    await chat.events()
    tab = await chat.connect()
    await follow(chat, tab)
    assert await stops_heard(chat, tab) == [str(chat.row.pk)]
    await tab[0].disconnect()


@BOTH
async def test_a_tab_that_followed_its_own_chat_hears_its_stop_once(chat, engine):  # noqa: F811
    chat.engine = engine
    task = await chat.start("Write an essay", [text(ESSAY)[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    await follow(chat, chat.first)
    await asyncio.sleep(0.3)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    assert await stops_heard(chat, chat.first) == [str(chat.row.pk)]


@BOTH
async def test_a_failure_names_its_reply(chat, engine):  # noqa: F811
    """A page that follows a run knows no other name for it, and stayed locked."""
    from ee.licensing.managed_ai import ManagedServiceError

    chat.engine = engine
    await chat.say("Hello", [ManagedServiceError("RATE_LIMITED", "x")])
    [failed] = [e for e in await chat.events() if e["type"] == "error"]
    [reply] = await chat.replies()
    assert failed["data"]["message_id"] == str(reply.pk)


# ── A cancel that gets lost ───────────────────────────────────────────────────


@BOTH
@pytest.mark.parametrize("tab", ["same", "other", "other-worker"])
async def test_a_stop_ends_the_run_also_when_a_library_swallows_the_cancel(
    chat,  # noqa: F811
    engine,
    tab,
    monkeypatch,
):
    """On Python 3.11 ``asyncio.wait_for`` loses a cancel that comes as its call ends.
    The run then went on to its end, and no further Stop had any effect."""
    chat.engine = engine
    swallowed = []
    writing = asyncio.Event()

    async def stream(payload, *args, **kwargs):
        for _ in range(30):
            yield text("word ")[0]
            # Nearly all of the time is spent here, so the cancel comes here.
            asyncio.get_running_loop().call_later(0.2, writing.set)
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                if swallowed:
                    raise
                swallowed.append(True)

    chat.model.stream = stream
    asks = chat.first if tab == "same" else await chat.connect()
    if tab == "other-worker":
        monkeypatch.setattr(consumers, "_ACTIVE_CONVERSATION_RUNS", {})
    task = await chat.start("Write an essay")
    await asyncio.wait_for(writing.wait(), 60)
    if tab == "other-worker":
        consumers._ACTIVE_CONVERSATION_RUNS.clear()
    await asks[0].send_json_to({"type": "stop", "conversation_id": str(chat.row.pk)})
    await asyncio.wait([task], timeout=5)
    assert swallowed == [True]
    assert task.done()
    [reply] = await chat.replies()
    assert MessageSerializer().get_stopped(reply) is True
    assert reply.content.startswith("word ")


async def test_a_run_that_puts_its_reply_away_is_not_cancelled_again(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(consumers, "CANCEL_AGAIN_SECONDS", 0.05)
    save = consumers.FalconAIConsumer._emit_turn_usage
    booked = []

    async def slow(consumer, *args):
        await asyncio.sleep(0.5)
        booked.append(True)
        await save(consumer, *args)

    monkeypatch.setattr(consumers.FalconAIConsumer, "_emit_turn_usage", slow)
    await stop_at_hang(chat, "Write an essay", [text(ESSAY)[0], HANG])
    assert booked == [True]
    [reply] = await chat.replies()
    assert reply.content == ESSAY
    assert await stops_heard(chat, chat.first) == [str(chat.row.pk)]
