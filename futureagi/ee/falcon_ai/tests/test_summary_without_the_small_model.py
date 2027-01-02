"""A long chat on an operator's own provider keeps what was said in it.

The summary asked one fixed small model. A provider without it refused every time,
and what was older than 30 messages was gone without a word.
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from ee.falcon_ai import llm_client
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.models import Conversation, Message
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    text,
)
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    chat,
    redis,
    sent,
)

OWN = {"anthropic": "claude-haiku-5-5", "openai": "grok-4.7", "vertex_ai": "gemini"}
SMALL = {
    "anthropic": "claude-haiku-4-5-20251001",
    "openai": "gpt-4o-mini",
    "vertex_ai": "gpt-4o-mini",
}


def events(*items) -> bytes:
    return b"".join(f"data: {json.dumps(item)}\n\n".encode() for item in items)


def reply_of(provider: str, said: str, finish: str = "stop") -> bytes:
    if provider == "anthropic":
        return events(
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 70, "output_tokens": 1}},
            },
            {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": said},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": {"stop": "end_turn"}.get(finish, finish)},
                "usage": {"output_tokens": 9},
            },
        )
    return events(
        {"choices": [{"delta": {"content": said}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": finish}]},
        {"choices": [], "usage": {"prompt_tokens": 70, "completion_tokens": 9}},
    )


@pytest.fixture
def provider_server(monkeypatch):
    """A provider that has only the models in ``known``."""
    asked: list[dict] = []
    world = {"known": set(), "status": 404, "finish": "stop", "asked": asked}

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append(body)
        if body["model"] not in world["known"]:
            return httpx.Response(world["status"], json={"error": "no such model"})
        is_claude = request.url.path.endswith("/messages")
        kind = "anthropic" if is_claude else "openai"
        if body.get("stream"):
            content = reply_of(kind, "The codeword is BLUEFINCH.", world["finish"])
            return httpx.Response(200, content=content)
        said = "From the small model."
        if is_claude:
            content = {"content": [{"type": "text", "text": said}]}
        else:
            content = {"choices": [{"message": {"content": said}}]}
        return httpx.Response(200, json=content)

    monkeypatch.setattr(
        llm_client,
        "_model_client_options",
        lambda: {"transport": httpx.MockTransport(answer)},
    )
    return world


def client_of(provider: str, **options) -> FalconLLMClient:
    return FalconLLMClient(
        provider=provider,
        model=OWN[provider],
        api_key="k",
        api_url="https://models.example.com",
        **options,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", list(OWN))
@pytest.mark.parametrize("status", [400, 403, 404])
async def test_the_chats_own_model_writes_it_when_the_small_one_is_refused(
    provider, status, provider_server
):
    provider_server.update(known={OWN[provider]}, status=status)
    client = client_of(provider)
    summary = await client.generate_summary("Summarize", "The codeword is BLUEFINCH")
    assert summary == "The codeword is BLUEFINCH."
    small, own = provider_server["asked"]
    assert (small["model"], own["model"]) == (SMALL[provider], OWN[provider])
    # Like a request of the chat, which the model is known to take.
    assert own["stream"] is True
    assert "BLUEFINCH" in json.dumps(own["messages"])
    assert own["messages"][-1]["role"] == "user"
    assert client._simple_input_tokens == 70
    assert client._simple_output_tokens >= 9


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_the_small_model_stays_where_the_provider_has_it(
    provider, provider_server
):
    provider_server["known"] = {SMALL[provider], OWN[provider]}
    summary = await client_of(provider).generate_summary("Summarize", "Hello")
    assert summary == "From the small model."
    assert [body["model"] for body in provider_server["asked"]] == [SMALL[provider]]


@pytest.mark.asyncio
async def test_a_summary_that_is_cut_off_is_none(provider_server):
    provider_server.update(known={OWN["openai"]}, finish="length")
    assert await client_of("openai").generate_summary("Summarize", "Hello") == ""


@pytest.mark.asyncio
async def test_bedrock_never_hears_the_name_of_another_vendor(monkeypatch):
    asked = []

    async def stream(client, messages, tools=None, **kwargs):
        asked.append((client.model, messages))
        yield {"choices": [{"delta": {"content": "Short."}, "finish_reason": "stop"}]}

    monkeypatch.setattr(FalconLLMClient, "_stream_bedrock", stream)
    client = FalconLLMClient(provider="bedrock", model="us.anthropic.claude-opus-5-6")
    assert await client.generate_summary("Summarize", "Hello") == "Short."
    assert [model for model, _ in asked] == ["us.anthropic.claude-opus-5-6"]


# ── No summary at all ─────────────────────────────────────────────────────────


async def long_chat(row, count: int = 60) -> None:
    start = timezone.now() - timedelta(hours=2)
    for n in range(count):
        said = f"Message {n}."
        if n == 2:
            said = "The codeword is BLUEFINCH."
        message = await Message._base_manager.acreate(
            conversation=row, role="assistant" if n % 2 else "user", content=said
        )
        await Message._base_manager.filter(pk=message.pk).aupdate(
            created_at=start + timedelta(minutes=n)
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("failure", ["error", "empty"])
async def test_without_a_summary_the_older_messages_stay(
    chat,  # noqa: F811
    engine,
    failure,
    monkeypatch,
):
    async def no_summary(client, *args):
        if failure == "error":
            raise httpx.ConnectError("no such host")
        return ""

    monkeypatch.setattr(FalconLLMClient, "generate_summary", no_summary)
    chat.engine = engine
    await long_chat(chat.row)
    await chat.say("What is the codeword?", text("BLUEFINCH."))
    asked = [m["content"] for m in chat.model.payloads[0]["messages"]]
    said = [content for content in asked if content.startswith("Message ")]
    assert "The codeword is BLUEFINCH." in asked
    # All of them, each once and in their order.
    assert said == [f"Message {n}." for n in range(60) if n != 2]
    row = await Conversation._base_manager.aget(pk=chat.row.pk)
    assert row.context_summary == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
async def test_of_too_many_older_messages_the_newest_stay(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    from ee.falcon_ai.context_manager import ContextManager

    async def no_summary(client, *args):
        return ""

    monkeypatch.setattr(FalconLLMClient, "generate_summary", no_summary)
    monkeypatch.setattr(
        ContextManager, "_estimate_tokens", lambda self, text: 1500 if text else 0
    )
    chat.engine = engine
    await long_chat(chat.row)
    await chat.say("What is the codeword?", text("I don't know."))
    request = sent(chat)
    # Room for 40 of these: the 30 of every turn, the question among them, and 10 more.
    # The first of those is a reply, and no history may begin with one.
    assert "Message 22." in request
    assert "Message 21." not in request


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["v1", "v2"])
@pytest.mark.parametrize("room", [None, 2_000, 2_010, 2_020, 0])
async def test_older_messages_begin_with_the_user_and_keep_to_their_room(profile, room):
    from ee.falcon_ai.context_manager import ContextManager

    def said(n):
        return {"role": "assistant" if n % 2 else "user", "content": f"{n:04d} " * 40}

    async def older():
        return [said(n) for n in range(400)]

    manager = ContextManager(profile=profile)
    recent = [said(n) for n in range(400, 410)]
    used = manager.estimate_messages_tokens(recent)
    limit = None if room is None else used + room
    history = await manager._with_older_messages(recent, older, limit)
    assert history[-10:] == recent
    assert history[0]["role"] == "user"
    most = manager.MAX_HISTORY_TOKENS // 2 if limit is None else limit
    assert manager.estimate_messages_tokens(history) <= max(most, used)
    assert len(history) > 10 or room == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_chat_with_a_summary_reads_no_older_messages(
    chat,  # noqa: F811
    monkeypatch,
):
    async def summary(client, *args):
        return "They agreed on a codeword."

    monkeypatch.setattr(FalconLLMClient, "generate_summary", summary)
    await long_chat(chat.row)
    await chat.say("What is the codeword?", text("BLUEFINCH."))
    assert "They agreed on a codeword." in sent(chat)
    assert "Message 40." not in sent(chat)
