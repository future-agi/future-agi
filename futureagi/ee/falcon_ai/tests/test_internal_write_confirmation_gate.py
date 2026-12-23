"""Unit tests for turn confirmation gating of internal mutating tools."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import sync_to_async

from ai_tools.base import ToolResult
from ai_tools.registry import registry
from ee.falcon_ai.agent import (
    AgentLoop,
    _canonical_tool_args,
    _is_internal_write_tool,
    _requires_turn_confirmation,
)
from ee.falcon_ai.models import Conversation

QUESTION = "Confirmation required before running"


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
