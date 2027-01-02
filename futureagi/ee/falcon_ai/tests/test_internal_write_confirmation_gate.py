"""Unit tests for turn confirmation gating of internal mutating tools."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import sync_to_async

from ai_tools.base import ToolResult
from ai_tools.registry import registry
from ee.falcon_ai.agent import (
    HIDDEN_VALUE_NOTE,
    HIDDEN_VALUE_REFUSAL,
    AgentLoop,
    _canonical_tool_args,
    _is_internal_write_tool,
    _requires_turn_confirmation,
)
from ee.falcon_ai.models import Conversation
from mcp_server.usage_helpers import REDACTED

QUESTION = "Confirmation required before running"
AGENT_ID = "9a1f6f0e-2b7c-4d53-8f0b-6f6d0c1b7e21"
KEY_REQUEST = "Set the key of my support agent to vk-typed-4f1c9a"
KEY_CHANGE = {"agent_id": AGENT_ID, "api_key": "vk-typed-4f1c9a"}
# How a held KEY_CHANGE is stored and shown to the model again.
HIDDEN_COPY = {"agent_id": AGENT_ID, "api_key": REDACTED}


def _model_that_plays(*turns):
    """Stream one (text, [(tool, arguments), ...]) turn per model call."""
    script = iter(turns)

    async def stream(_messages, _tools=None):
        text, calls = next(script)
        if text:
            yield {
                "model": "test-model",
                "choices": [{"delta": {"content": text}, "finish_reason": None}],
            }
        delta = {}
        if calls:
            delta["tool_calls"] = [
                {
                    "index": index,
                    "id": f"call_{index}",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
                for index, (name, arguments) in enumerate(calls)
            ]
        yield {
            "model": "test-model",
            "choices": [
                {"delta": delta, "finish_reason": "tool_calls" if calls else "stop"}
            ],
        }

    return stream


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_question_is_streamed_as_text_and_yes_runs_each_held_call_once(
    falcon_context, conversation
) -> None:
    first = ("create_dataset", {"new_dataset_name": "Checkout failures"})
    second = ("create_dataset", {"new_dataset_name": "Slow replies"})
    request = "Look at this project and create two datasets from it"
    events: list[dict] = []

    async def send(event):
        events.append(event)

    with (
        patch.object(
            registry.get("list_datasets"),
            "run",
            return_value=ToolResult(
                content='{"datasets":[],"total_pages":0,"total_count":0}'
            ),
        ),
        patch.object(
            registry.get("create_dataset"),
            "run",
            return_value=ToolResult(
                content=json.dumps(
                    {
                        "message": "Empty dataset created successfully",
                        "dataset_id": "5b0a7d52-6c1e-4f0e-9f57-0d5f6f6f1a11",
                        "dataset_name": "Checkout failures",
                        "dataset_model_type": "GenerativeLLM",
                    }
                )
            ),
        ) as create_run,
    ):
        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_plays(
            ("I will look first.", [("list_datasets", {})]),
            ("Now I create both.\n", [first, second]),
        )
        held = await agent.run(request, [], send, context_page="tracing")

        create_run.assert_not_called()
        assert held["finish_reason"] == "confirmation_required"
        deltas = [e["data"] for e in events if e["type"] == "text_delta"]
        # The live reply is the saved reply, with the question in it once.
        assert "".join(d["delta"] for d in deltas) == held["content"]
        assert {d["message_id"] for d in deltas} == {held["id"]}
        assert deltas[-1]["delta"].startswith(f"\n\n{QUESTION}")
        assert held["content"].count(QUESTION) == 1
        # It names an answer that works, and creating a dataset destroys nothing.
        assert held["content"].endswith('Reply "yes" to proceed, or "cancel" to stop.')
        assert "destructive" not in held["content"]
        for _, arguments in (first, second):
            assert arguments["new_dataset_name"] in deltas[-1]["delta"]

        # The next message starts from the saved rows, as the socket loads them.
        saved = await sync_to_async(Conversation.no_workspace_objects.get)(
            pk=conversation.pk
        )
        history = [
            {"role": "user", "content": request, "tool_calls": [], "files": []},
            {
                "role": "assistant",
                "content": held["content"],
                "tool_calls": held["tool_calls"],
                "files": [],
            },
        ]
        agent = AgentLoop(falcon_context, saved)
        agent.llm_client.stream_completion = _model_that_plays(
            ("", [first]), ("", [second]), ("", [first])
        )
        done = await agent.run("yes", history, AsyncMock(), context_page="tracing")

    # "yes" names no topic: the page's own mode does not list create_dataset.
    assert agent.mode == "tracing"
    assert [c.args[0] for c in create_run.call_args_list] == [first[1], second[1]]
    assert done["finish_reason"] == "confirmation_required"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_yes_shows_the_model_long_held_arguments_in_full(
    falcon_context, conversation
) -> None:
    arguments = {
        "dataset_id": "5b0a7d52-6c1e-4f0e-9f57-0d5f6f6f1a11",
        "rows": [{"cells": [{"column_name": "input", "value": "row text " * 700}]}],
    }
    request = "Add these rows to my dataset"
    agent = AgentLoop(falcon_context, conversation)
    agent.llm_client.stream_completion = _model_that_plays(
        ("", [("add_dataset_rows", arguments)])
    )
    held = await agent.run(
        request,
        [],
        AsyncMock(),
        context_page="datasets",
        initial_outside_content=True,
    )
    assert held["finish_reason"] == "confirmation_required"

    history = [
        {"role": "user", "content": request, "tool_calls": [], "files": []},
        {
            "role": "assistant",
            "content": held["content"],
            "tool_calls": held["tool_calls"],
            "files": [],
        },
    ]
    seen: list[dict] = []
    reply = _model_that_plays(("Done.", []))

    async def stream(messages, _tools=None):
        seen.extend(messages)
        async for chunk in reply(messages):
            yield chunk

    agent = AgentLoop(falcon_context, conversation)
    agent.llm_client.stream_completion = stream
    await agent.run("yes", history, AsyncMock(), context_page="datasets")

    # The saved question itself is cut: it is longer than history keeps.
    assert "[truncated" in seen[-2]["content"]
    assert _canonical_tool_args(arguments) in seen[-2]["content"]
    assert HIDDEN_VALUE_NOTE not in seen[-2]["content"]


@pytest.fixture
def update_agent_run():
    """The agent tools with canned answers; yields the spy of the change."""
    listed = {
        "count": 1,
        "results": [{"id": AGENT_ID, "agent_name": "Support"}],
        "total_pages": 1,
        "current_page": 1,
        "has_more": False,
    }
    updated = {
        "message": "Agent definition updated successfully",
        "agent": {"id": AGENT_ID, "agent_name": "Support", "api_key": "vk-t...1c9a"},
    }
    with (
        patch.object(
            registry.get("list_agents"),
            "run",
            return_value=ToolResult(content=json.dumps(listed)),
        ),
        patch.object(
            registry.get("update_agent"),
            "run",
            return_value=ToolResult(content=json.dumps(updated)),
        ) as run,
    ):
        yield run


async def _hold_key_change(context, conversation) -> dict:
    """Look the agent up first, so the change of its key is held."""
    agent = AgentLoop(context, conversation)
    agent.llm_client.stream_completion = _model_that_plays(
        ("", [("list_agents", {})]), ("", [("update_agent", KEY_CHANGE)])
    )
    held = await agent.run(KEY_REQUEST, [], AsyncMock(), context_page="agents")
    assert held["finish_reason"] == "confirmation_required"
    [pending] = conversation.metadata["pending_destructive_confirmation"]
    assert pending["args"] == HIDDEN_COPY
    return held


async def _say_yes(context, conversation, held, *turns, **options):
    """Answer "yes"; return the reply and the messages of each model call."""
    history = [
        {"role": "user", "content": KEY_REQUEST, "tool_calls": [], "files": []},
        {
            "role": "assistant",
            "content": held["content"],
            "tool_calls": held["tool_calls"],
            "files": [],
        },
    ]
    seen: list[list[dict]] = []
    play = _model_that_plays(*turns)

    async def stream(messages, _tools=None):
        seen.append([dict(message) for message in messages])
        async for chunk in play(messages):
            yield chunk

    agent = AgentLoop(context, conversation)
    agent.llm_client.stream_completion = stream
    reply = await agent.run(
        "yes", history, AsyncMock(), context_page="agents", **options
    )
    return reply, seen


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_yes_saves_the_typed_key_and_never_its_hidden_copy(
    falcon_context, conversation, update_agent_run
) -> None:
    held = await _hold_key_change(falcon_context, conversation)
    update_agent_run.assert_not_called()

    reply, seen = await _say_yes(
        falcon_context,
        conversation,
        held,
        ("", [("update_agent", HIDDEN_COPY)]),
        ("", [("update_agent", KEY_CHANGE)]),
        ("The key is saved.", []),
    )

    # The refused copy leaves the confirmation in place for the real call.
    assert [c.args[0] for c in update_agent_run.call_args_list] == [KEY_CHANGE]
    assert reply["finish_reason"] == "stop"
    assert [c["status"] for c in reply["tool_calls"]] == ["error", "completed"]
    held_block = [m for m in seen[0] if m["role"] == "assistant"][-1]["content"]
    assert _canonical_tool_args(HIDDEN_COPY) in held_block
    assert held_block.endswith(HIDDEN_VALUE_NOTE)
    # The bare text: inside a recorded-data block the model must not act on it.
    [answer] = [m for m in seen[1] if m["role"] == "tool"]
    assert answer["content"] == HIDDEN_VALUE_REFUSAL
    assert "ask the user" in answer["content"]
    for text in (held_block, answer["content"]):
        assert "value the user typed" in text
        # Ids and digests are hidden too, and the user never typed those.
        assert "id, digest or number from a tool, call that tool again" in text
    # Later turns and the chat show this summary, which is cut when too long.
    assert reply["tool_calls"][0]["result_summary"] == HIDDEN_VALUE_REFUSAL


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_refused_hidden_copy_does_not_make_the_next_call_ask_again(
    falcon_context, conversation, update_agent_run
) -> None:
    """Nothing is read and no question is open, so only the refusal could hold it."""
    retry = {**KEY_CHANGE, "agent_name": "Support"}
    agent = AgentLoop(falcon_context, conversation)
    agent._maybe_generate_title = AsyncMock(return_value=None)
    agent.llm_client.stream_completion = _model_that_plays(
        ("", [("update_agent", HIDDEN_COPY)]),
        ("", [("update_agent", retry)]),
        ("The key is saved.", []),
    )

    reply = await agent.run(KEY_REQUEST, [], AsyncMock(), context_page="agents")

    assert [c.args[0] for c in update_agent_run.call_args_list] == [retry]
    assert reply["finish_reason"] == "stop"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_call_unlike_the_agreed_one_is_asked_about_and_then_runs_once(
    falcon_context, conversation, update_agent_run
) -> None:
    """The user agreed to a new key, after a lookup. The new name is news to them."""
    held = await _hold_key_change(falcon_context, conversation)
    renamed = {**KEY_CHANGE, "agent_name": "Support"}

    asked, _ = await _say_yes(
        falcon_context,
        conversation,
        held,
        ("", [("update_agent", HIDDEN_COPY)]),
        ("", [("update_agent", renamed)]),
    )
    update_agent_run.assert_not_called()
    assert asked["finish_reason"] == "confirmation_required"
    assert '"agent_name":"Support"' in asked["content"]

    # The second yes is the last one, whatever the model tries first.
    done, _ = await _say_yes(
        falcon_context,
        conversation,
        asked,
        ("", [("update_agent", HIDDEN_COPY)]),
        ("", [("update_agent", renamed), ("update_agent", renamed)]),
        ("The key is saved.", []),
    )
    assert [c.args[0] for c in update_agent_run.call_args_list] == [renamed]
    assert done["finish_reason"] == "stop"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("copy_was_confirmed", [False, True])
async def test_hidden_copy_is_refused_when_it_would_be_held_or_was_confirmed(
    falcon_context, conversation, update_agent_run, copy_was_confirmed
) -> None:
    held = await _hold_key_change(falcon_context, conversation)
    if copy_was_confirmed:
        # Chats from before the refusal can have the copy itself on hold.
        [pending] = conversation.metadata["pending_destructive_confirmation"]
        pending["args_digest"] = hashlib.sha256(
            _canonical_tool_args(HIDDEN_COPY).encode("utf-8")
        ).hexdigest()

    reply, _ = await _say_yes(
        falcon_context,
        conversation,
        held,
        ("", [("update_agent", HIDDEN_COPY)]),
        ("Which key should I save?", []),
        initial_outside_content=True,
    )

    update_agent_run.assert_not_called()
    assert reply["finish_reason"] == "stop"
    assert "pending_destructive_confirmation" not in conversation.metadata


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_refused_hidden_copy_does_not_stop_the_call_beside_it(
    falcon_context, conversation, update_agent_run
) -> None:
    held = await _hold_key_change(falcon_context, conversation)

    reply, _ = await _say_yes(
        falcon_context,
        conversation,
        held,
        ("", [("update_agent", HIDDEN_COPY), ("list_agents", {})]),
        # The lookup counts as outside content, but this call was confirmed.
        ("", [("update_agent", KEY_CHANGE)]),
        ("The key is saved.", []),
    )

    assert [c.args[0] for c in update_agent_run.call_args_list] == [KEY_CHANGE]
    assert reply["finish_reason"] == "stop"
    assert [(c["tool_name"], c["status"]) for c in reply["tool_calls"]] == [
        ("update_agent", "error"),
        ("list_agents", "completed"),
        ("update_agent", "completed"),
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "answer"),
    [
        (
            "update_dataset_cell",
            {
                "dataset_id": "5b0a7d52-6c1e-4f0e-9f57-0d5f6f6f1a11",
                "row_id": "0d4b8a5e-7a2f-4f59-8f3c-2f8f0b7c1d22",
                "column_id": "c1f7e2a9-3b64-4a0d-9d2e-5e6f7a8b9c33",
                "new_value": REDACTED,
            },
            "Cell value updated successfully",
        ),
        (
            "list_skills",
            {"content_search": REDACTED},
            {
                "results": [],
                "count": 0,
                "page": 1,
                "page_size": 20,
                "total_pages": 0,
            },
        ),
    ],
)
async def test_filter_text_that_is_ordinary_data_reaches_the_tool(
    falcon_context, conversation, name, arguments, answer
) -> None:
    tool = registry.get(name)
    with patch.object(
        tool, "run", return_value=ToolResult(content=json.dumps(answer))
    ) as run:
        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_plays(
            ("", [(name, arguments)]), ("Done.", [])
        )
        reply = await agent.run(
            f"Use exactly {REDACTED} here", [], AsyncMock(), tools_override=[tool]
        )

    assert [c.args[0] for c in run.call_args_list] == [arguments]
    assert reply["finish_reason"] == "stop"


def test_internal_mutating_tool_requires_confirmation_after_outside_content() -> None:
    tool = SimpleNamespace(
        name="update_dataset",
        category="datasets",
        annotations={"readOnlyHint": False, "destructiveHint": False},
    )

    assert _is_internal_write_tool(tool) is True
    assert _requires_turn_confirmation(tool, outside_content=False) is False
    assert _requires_turn_confirmation(tool, outside_content=True) is True


def test_internal_is_read_only_false_property_requires_confirmation() -> None:
    tool = SimpleNamespace(
        name="create_prompt",
        category="prompts",
        is_read_only=False,
    )

    assert _is_internal_write_tool(tool) is True
    assert _requires_turn_confirmation(tool, outside_content=False) is False
    assert _requires_turn_confirmation(tool, outside_content=True) is True


def test_read_only_and_trace_finding_tools_are_not_paused() -> None:
    read_tool = SimpleNamespace(
        name="get_dataset",
        category="datasets",
        annotations={"readOnlyHint": True},
    )
    unannotated_read = SimpleNamespace(
        name="read_trace_span",
        category="tracing",
    )
    finding_tool = SimpleNamespace(
        name="submit_trace_finding",
        category="error_feed",
        annotations={"readOnlyHint": False},
    )

    for tool in (read_tool, unannotated_read, finding_tool):
        assert _is_internal_write_tool(tool) is False
        assert _requires_turn_confirmation(tool, outside_content=True) is False
