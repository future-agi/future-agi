"""A model that falls silent: the person hears of it, and the chat gives up in time.

The chat waited five minutes without a word, and then asked again.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from ee.falcon_ai import agent, consumers, llm_client
from ee.falcon_ai.llm_client import CHAT_SILENCE_LIMITS, FalconLLMClient
from ee.falcon_ai.model_errors import TIMED_OUT, model_error_text
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    HANG,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    text,
)
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    chat,
    redis,
)

WORD = {"choices": [{"delta": {"content": "Two"}, "finish_reason": None}]}
END = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
ROLE = {"choices": [{"delta": {"role": "assistant", "content": ""}}]}
CLAUDE_START = {"type": "message_start", "message": {"usage": {"input_tokens": 7}}}
CLAUDE_WORD = {
    "type": "content_block_delta",
    "delta": {"type": "text_delta", "text": "Two"},
}
FIRST, NEXT = 0.6, 0.15


class Pieces(httpx.AsyncByteStream):
    """Events as lines; a number is a pause in seconds."""

    def __init__(self, *pieces):
        self.pieces = pieces

    async def __aiter__(self):
        for piece in self.pieces:
            if isinstance(piece, int | float):
                # A gateway sends comments while it waits.
                for _ in range(round(piece / 0.05)):
                    yield b": waiting\n\n"
                    await asyncio.sleep(0.05)
            else:
                yield f"data: {json.dumps(piece)}\n\n".encode()


@pytest.fixture
def server(monkeypatch):
    """Replays one list of pieces per request."""
    world = {"replies": [], "asked": 0}

    def answer(request):
        world["asked"] += 1
        return httpx.Response(200, stream=Pieces(*world["replies"].pop(0)))

    monkeypatch.setattr(
        llm_client,
        "_model_client_options",
        lambda: {"transport": httpx.MockTransport(answer)},
    )
    return world


def client_of(provider, limits=(FIRST, NEXT), features=None):
    client = FalconLLMClient(
        provider=provider, model="m", api_key="k", api_url="https://m.example.com"
    )
    client.silence_limits = limits
    client.provider_features = features
    return client


async def read(client, **options):
    messages = [{"role": "user", "content": "How many?"}]
    chunks = []
    stream = client.stream_with_retry(messages, **options)
    async for chunk in stream:
        for choice in chunk.get("choices") or []:
            chunks.append((choice.get("delta") or {}).get("content") or "")
    return "".join(chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("features", [None, "v2"])
@pytest.mark.parametrize(
    ("provider", "word"), [("openai", WORD), ("anthropic", CLAUDE_WORD)]
)
async def test_a_silence_in_the_middle_ends_the_wait(server, provider, word, features):
    server["replies"] = [[word, 30]]
    began = asyncio.get_running_loop().time()
    with pytest.raises(httpx.ReadTimeout) as caught:
        await read(client_of(provider, features=features), max_retries=1)
    assert asyncio.get_running_loop().time() - began < 5
    assert model_error_text(caught.value) == TIMED_OUT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "start", "word"),
    [("openai", ROLE, WORD), ("anthropic", CLAUDE_START, CLAUDE_WORD)],
)
async def test_a_model_may_think_longer_before_its_first_word(
    server, provider, start, word
):
    # Longer than a pause in the text may be, behind an event that says nothing yet.
    server["replies"] = [[start, 2 * NEXT, word]]
    assert await read(client_of(provider), max_retries=1) == "Two"


@pytest.mark.asyncio
async def test_a_model_that_never_begins_is_given_up_too(server):
    server["replies"] = [[ROLE, 30]]
    with pytest.raises(httpx.ReadTimeout):
        await read(client_of("openai"), max_retries=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "asked"), [([WORD, 30], 2), ([ROLE, 30], 1)], ids=["middle", "start"]
)
async def test_a_silent_model_is_asked_once_more_only_in_the_middle(
    server, monkeypatch, reply, asked
):
    """Before its first word it has had five minutes already."""
    monkeypatch.setattr(llm_client.random, "random", lambda: 0.0)
    server["replies"] = [reply] * 3
    with pytest.raises(httpx.ReadTimeout):
        await read(client_of("openai", (0.1, 0.1)))
    assert server["asked"] == asked


@pytest.mark.asyncio
@pytest.mark.parametrize("features", [None, "v2"])
async def test_a_reply_that_is_asked_for_again_is_announced(
    server, features, monkeypatch
):
    """The old loop was not told, and put the whole answer behind the half one."""
    monkeypatch.setattr(llm_client.random, "random", lambda: 0.0)
    server["replies"] = [[WORD, 30], [WORD, END]]
    client = client_of("openai", features=features)
    client.needs_whole_replies = True
    got = []
    async for chunk in client.stream_with_retry([{"role": "user", "content": "?"}]):
        got.append("again" if chunk.get("restarted") else "chunk")
    assert got == ["chunk", "again", "chunk", "chunk"]


@pytest.mark.asyncio
async def test_only_a_chat_has_the_limits(server):
    server["replies"] = [[WORD, 2 * NEXT, WORD]]
    client = client_of("openai", limits=None)
    assert client._http_timeout() == 300.0
    assert await read(client) == "TwoTwo"
    assert FalconLLMClient().silence_limits is None


@pytest.mark.asyncio
async def test_the_managed_route_has_them_as_well(monkeypatch):
    from ee.licensing import managed_ai

    async def stream(payload):
        yield WORD
        await asyncio.sleep(30)

    monkeypatch.setattr(managed_ai, "stream_chat_completion", stream)
    client = FalconLLMClient()
    client.silence_limits = (FIRST, NEXT)
    with pytest.raises(httpx.ReadTimeout):
        await read(client, max_retries=1)


def test_the_limits_leave_room_for_the_longest_reply_measured():
    first, between = CHAT_SILENCE_LIMITS
    assert first > between > 82.13


def test_a_chat_waits_for_the_first_word_as_long_as_ever():
    """An operator's own model may think for more than three minutes without a sign."""
    client = client_of("openai", limits=None)
    as_ever = client._http_timeout()
    client.silence_limits = CHAT_SILENCE_LIMITS
    assert client._http_timeout() == CHAT_SILENCE_LIMITS[0] == as_ever == 300.0


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_the_person_is_told_once_that_the_model_is_slow(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    monkeypatch.setattr(agent, "SLOW_MODEL_SECONDS", 0.3)
    chat.engine = engine
    task = await chat.start("How many?", [text("Two")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    await asyncio.sleep(2.5)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    frames = [e for e in await chat.events() if e["type"] == "model_slow"]
    assert [f["data"]["message"] for f in frames] == [agent.SLOW_MODEL_TEXT]
    [reply] = await chat.replies()
    assert frames[0]["data"]["message_id"] == str(reply.pk)
    assert agent.SLOW_MODEL_TEXT not in reply.content


@pytest.mark.asyncio
async def test_a_client_that_hears_of_the_model_says_when(server):
    """Claude's tool calls are held back until they are whole: no silence."""
    piece = {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": "x"},
    }
    server["replies"] = [[CLAUDE_START, 0.1, piece, 30]]
    client = client_of("anthropic", features="v2")
    with pytest.raises(httpx.ReadTimeout):
        await read(client, max_retries=1)
    assert client.heard_at > 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_model_that_is_heard_of_is_not_called_slow(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    monkeypatch.setattr(agent, "SLOW_MODEL_SECONDS", 1.5)
    loops = []

    class Seen(agent.AgentLoop):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            loops.append(self)

    monkeypatch.setattr(consumers, "AgentLoop", Seen)
    chat.engine = engine
    task = await chat.start("How many?", [text("Two")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    for _ in range(30):
        loops[0].llm_client.heard_at = time.monotonic()
        await asyncio.sleep(0.1)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    assert "model_slow" not in [e["type"] for e in await chat.events()]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_a_quick_model_is_not_called_slow(chat, engine):  # noqa: F811
    chat.engine = engine
    await chat.say("How many?", text("Two."))
    assert "model_slow" not in [e["type"] for e in await chat.events()]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_the_start_of_a_broken_reply_is_neither_kept_nor_shown(chat, engine):  # noqa: F811
    from ee.falcon_ai.tests.test_flag_off_golden import calls

    chat.engine = engine
    broken = [text("Tracing sho")[0], {"choices": [], "restarted": True}]
    await chat.say(
        "How many?",
        calls(("list_datasets", {}), say="Looking."),
        [*broken, *text("Tracing shows two.")],
    )
    [reply] = await chat.replies()
    assert reply.content.startswith("Looking.")
    assert reply.content.endswith("Tracing shows two.")
    assert reply.content.count("Tracing") == 1
    # What a page shows that follows the frames.
    page = ""
    for event in await chat.events():
        if event["type"] == "text_delta":
            page += event["data"]["delta"]
        elif event["type"] == "reply_restarted":
            page = event["data"]["content"]
    assert page == reply.content
