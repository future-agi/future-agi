"""A rename saved during the first reply is not replaced by the generated title."""

from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async

from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.models import Conversation
from ee.falcon_ai.tests.test_run_access import ANSWER, _open_socket, _run_turn
from ee.falcon_ai.tests.test_workspace_memories import _conversation, _member

pytestmark = pytest.mark.django_db(transaction=True)

DEFAULT_TITLE = "New conversation"
MANUAL_TITLE = "Launch checklist"
GENERATED_TITLE = "Generated text"


def _stored_title(conversation):
    return Conversation.no_workspace_objects.get(pk=conversation.pk).title


def _rename(conversation, title):
    Conversation.no_workspace_objects.filter(pk=conversation.pk).update(title=title)


@pytest.mark.parametrize("renamed", [True, False])
def test_generated_title_applies_only_to_the_default_title(
    renamed, organization, workspace
):
    from ee.falcon_ai.llm_client import FalconLLMClient

    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    conversation = _conversation(member, organization, workspace)
    _rename(conversation, DEFAULT_TITLE)

    async def stream(client, messages, tools=None, **kwargs):
        text = ANSWER
        if "Generate a short title" in messages[0]["content"]:
            if renamed:
                # The PATCH lands while the title model call is running.
                await sync_to_async(_rename)(conversation, MANUAL_TITLE)
            text = GENERATED_TITLE
        yield {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}

    with patch.object(FalconLLMClient, "stream_with_retry", stream):
        sent, _ = _run_turn(consumer, conversation, None)

    if renamed:
        assert _stored_title(conversation) == MANUAL_TITLE
        assert "title_generated" not in sent
    else:
        assert _stored_title(conversation) == GENERATED_TITLE
        assert "title_generated" in sent


@pytest.mark.parametrize("renamed", [True, False])
def test_agent_without_pending_updates_keeps_a_renamed_title(
    renamed, falcon_context, conversation
):
    _rename(conversation, DEFAULT_TITLE)
    conversation.title = DEFAULT_TITLE
    agent = AgentLoop(falcon_context, conversation)
    send = AsyncMock()

    async def stream(messages, tools=None, max_retries=0):
        if renamed:
            await sync_to_async(_rename)(conversation, MANUAL_TITLE)
        yield {"choices": [{"delta": {"content": GENERATED_TITLE}}]}

    agent.llm_client.stream_with_retry = stream

    title = async_to_sync(agent._maybe_generate_title)("Hi", ANSWER, send)

    if renamed:
        assert title is None
        assert _stored_title(conversation) == MANUAL_TITLE
        send.assert_not_awaited()
    else:
        assert title == GENERATED_TITLE
        assert _stored_title(conversation) == GENERATED_TITLE
        send.assert_awaited_once()


@pytest.mark.parametrize("answer", [ANSWER, ""])
def test_the_request_for_a_title_ends_with_the_user(
    answer, falcon_context, conversation
):
    """Claude and Gemini refuse a request that ends with the assistant's words, so no
    chat got a title from them."""
    conversation.title = DEFAULT_TITLE
    _rename(conversation, DEFAULT_TITLE)
    agent = AgentLoop(falcon_context, conversation)
    asked = []

    async def stream(messages, tools=None, max_retries=0):
        asked.extend(messages)
        yield {"choices": [{"delta": {"content": GENERATED_TITLE}}]}

    agent.llm_client.stream_with_retry = stream
    title = async_to_sync(agent._maybe_generate_title)("Hi", answer, AsyncMock())

    assert title == GENERATED_TITLE
    assert asked[-1]["role"] == "user"
    # No provider takes an empty message.
    assert all(message["content"] for message in asked)
    if answer:
        assert {"role": "assistant", "content": ANSWER} in asked
