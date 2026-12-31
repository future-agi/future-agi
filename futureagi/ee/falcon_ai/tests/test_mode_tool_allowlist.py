"""Regression tests ensuring Falcon AgentLoop runs only current-mode tools.

Each test exercises ``AgentLoop.run`` end-to-end against real PostgreSQL rows
and the real ``ai_tools.registry`` (stubbing only the LLM stream):

  - Calling ``render_widget`` outside Imagine mode (``general``, ``tracing``,
    ``datasets``) is refused with a tool error, never executes the tool, and
    never emits a ``widget_render`` event.
  - Calling another mode-restricted tool (``create_workspace`` in ``datasets``
    mode, ``web_search`` in ``datasets`` mode without an enabling skill) is
    refused with a tool error, never executes the tool, and writes nothing to
    the database.
  - Tools that ARE in the current mode's ``_all_tools`` list — including
    ``render_widget`` in Imagine mode, active tools, deferred tools auto-loaded
    from ``_all_tools``, and tools added by an active skill — still execute.
  - ``tools_override`` preserves its explicit permission-denied refusal.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import sync_to_async

from accounts.models.workspace import Workspace
from ai_tools.base import ToolResult
from ai_tools.registry import registry
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.models import Skill

RENDER_ALL = {
    "action": "replace_all",
    "widgets": [{"type": "metric_card", "title": "Runs", "config": {"value": 5}}],
}


def _model_that_always_calls(
    tool_name: str,
    arguments: dict,
    *,
    recorded_messages: list[list[dict]] | None = None,
):
    """Stream a single call to ``tool_name`` even if it was not offered."""
    turn = {"count": 0}

    async def stream(messages, tools=None):
        turn["count"] += 1
        if recorded_messages is not None:
            recorded_messages.append(list(messages))
        if turn["count"] == 1:
            call = {
                "index": 0,
                "id": "call_1",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps(arguments),
                },
            }
            yield {
                "choices": [
                    {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
                ],
                "model": "test-model",
            }
            return
        yield {
            "choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}],
            "model": "test-model",
        }

    return stream


def _events(send_callback: AsyncMock, event_type: str) -> list[dict]:
    return [
        call.args[0]
        for call in send_callback.call_args_list
        if call.args[0]["type"] == event_type
    ]


@pytest.mark.django_db(transaction=True)
class TestModeToolAllowlist:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("context_page", "expected_mode"),
        [
            ("general", "general"),
            ("tracing", "tracing"),
            ("datasets", "datasets"),
        ],
    )
    async def test_render_widget_outside_imagine_is_refused_and_not_executed(
        self, falcon_context, conversation, context_page, expected_mode
    ):
        widget_tool = registry.get("render_widget")
        assert widget_tool is not None

        agent = AgentLoop(falcon_context, conversation)
        recorded_messages: list[list[dict]] = []
        agent.llm_client.stream_completion = _model_that_always_calls(
            "render_widget", RENDER_ALL, recorded_messages=recorded_messages
        )
        send_callback = AsyncMock()

        with patch.object(widget_tool, "run", wraps=widget_tool.run) as spy_widget_run:
            result = await agent.run(
                "Hello there", [], send_callback, context_page=context_page
            )

        assert agent.mode == expected_mode
        assert "render_widget" not in {t.name for t in agent._all_tools}
        spy_widget_run.assert_not_called()
        assert _events(send_callback, "widget_render") == []

        [call] = result["tool_calls"]
        assert call["tool_name"] == "render_widget"
        assert call["status"] == "error"
        assert f"not available in '{expected_mode}' mode" in call["result_full"]

        [tool_result_event] = _events(send_callback, "tool_call_result")
        assert tool_result_event["data"]["status"] == "error"
        assert len(recorded_messages) == 2
        tool_reply = next(m for m in recorded_messages[1] if m.get("role") == "tool")
        assert f"not available in '{expected_mode}' mode" in tool_reply["content"]

    @pytest.mark.asyncio
    async def test_render_widget_in_imagine_mode_still_runs(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_always_calls(
            "render_widget", RENDER_ALL
        )
        send_callback = AsyncMock()

        result = await agent.run(
            "Hello there", [], send_callback, context_page="imagine"
        )

        assert agent.mode == "imagine"
        assert "render_widget" in {t.name for t in agent._all_tools}
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("render_widget", "completed")
        [widget_event] = _events(send_callback, "widget_render")
        assert widget_event["data"]["widgets"][0]["title"] == "Runs"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("focus", "added_tool"),
        [
            ("datasets", "add_dataset_rows"),
            ("evaluations", "get_eval_template"),
            ("experiments", "get_experiment"),
            ("prompts", "list_prompt_versions"),
        ],
    )
    async def test_imagine_context_pick_adds_its_tools_and_keeps_the_canvas(
        self, falcon_context, conversation, focus, added_tool
    ):
        """The pick reaches the model as tools and as text; the widget still draws."""
        agent = AgentLoop(falcon_context, conversation)
        recorded_messages: list[list[dict]] = []
        agent.llm_client.stream_completion = _model_that_always_calls(
            "render_widget", RENDER_ALL, recorded_messages=recorded_messages
        )
        send_callback = AsyncMock()

        result = await agent.run(
            "Compare this trace with what we have",
            [],
            send_callback,
            context_page="imagine",
            # What the web chat sends: the page stays, the pick comes beside it.
            context_info={
                "page": "imagine",
                "focus": focus,
                "entity_type": "trace",
                "entity_id": "9a1f6f0e-2b7c-4d53-8f0b-6f6d0c1b7e21",
                "extra": {"projectId": "p-1", "instruction": "You are in IMAGINE mode"},
            },
        )

        assert agent.mode == "imagine"
        assert added_tool in {t.name for t in agent._all_tools}
        # Offered with their full definition, however the message ranks the rest.
        offered = {t.name for t in agent.tools}
        assert {"render_widget", "get_trace", "get_span"} <= offered
        assert len(offered) <= 40
        system_prompt = recorded_messages[0][0]["content"]
        assert f"the user chose the {focus} context" in system_prompt
        assert "You are in IMAGINE mode" in system_prompt
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("render_widget", "completed")
        assert len(_events(send_callback, "widget_render")) == 1

    @pytest.mark.asyncio
    async def test_mode_restricted_create_workspace_in_datasets_mode_is_refused(
        self, falcon_context, conversation
    ):
        workspace_tool = registry.get("create_workspace")
        assert workspace_tool is not None

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_always_calls(
            "create_workspace", {"name": "rogue-workspace"}
        )
        send_callback = AsyncMock()

        with patch.object(
            workspace_tool, "run", wraps=workspace_tool.run
        ) as spy_workspace_run:
            result = await agent.run(
                "Hello there", [], send_callback, context_page="datasets"
            )

        assert agent.mode == "datasets"
        assert "create_workspace" not in {t.name for t in agent._all_tools}
        spy_workspace_run.assert_not_called()
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("create_workspace", "error")
        assert "not available in 'datasets' mode" in call["result_full"]
        assert result["completion_card"] is None

        created = await sync_to_async(
            Workspace.no_workspace_objects.filter(name="rogue-workspace").count
        )()
        assert created == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("use_skill", "expected_status"),
        [
            (False, "error"),
            (True, "completed"),
        ],
    )
    async def test_web_search_in_datasets_mode_refused_unless_skill_offers_it(
        self, falcon_context, conversation, use_skill, expected_status
    ):
        search_tool = registry.get("web_search")
        assert search_tool is not None

        skill = (
            Skill(
                name="Source Check",
                instructions="Look up a public reference.",
                tool_names=["web_search"],
            )
            if use_skill
            else None
        )
        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_always_calls(
            "web_search", {"query": "future agi"}
        )
        send_callback = AsyncMock()

        with patch.object(
            search_tool,
            "run",
            return_value=ToolResult(content="Found public reference."),
        ) as mock_search_run:
            result = await agent.run(
                "Hello there",
                [],
                send_callback,
                context_page="datasets",
                skill=skill,
            )

        assert agent.mode == "datasets"
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("web_search", expected_status)
        if use_skill:
            mock_search_run.assert_called_once()
            assert "Found public reference." in call["result_full"]
        else:
            mock_search_run.assert_not_called()
            assert "not available in 'datasets' mode" in call["result_full"]

    @pytest.mark.asyncio
    async def test_deferred_tool_in_mode_all_tools_still_autoloads_and_runs(
        self, falcon_context, conversation
    ):
        def defer_whoami(tools, *args, **kwargs):
            return [t for t in tools if t.name != "whoami"]

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_always_calls("whoami", {})
        send_callback = AsyncMock()

        with patch("ee.falcon_ai.agent.filter_tools_for_message", defer_whoami):
            result = await agent.run(
                "Hello there", [], send_callback, context_page="general"
            )

        assert agent.mode == "general"
        assert "whoami" in {t.name for t in agent._all_tools}
        assert "whoami" in {t.name for t in agent.tools}
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("whoami", "completed")
        assert falcon_context.user.email in call["result_full"]

    @pytest.mark.asyncio
    async def test_tools_override_preserves_explicit_permission_denied_refusal(
        self, falcon_context, conversation
    ):
        whoami_tool = registry.get("whoami")
        assert whoami_tool is not None

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_always_calls("whoami", {})
        send_callback = AsyncMock()

        with patch.object(whoami_tool, "run", wraps=whoami_tool.run) as spy_run:
            result = await agent.run(
                "Hello there",
                [],
                send_callback,
                context_page="general",
                tools_override=[],
            )

        spy_run.assert_not_called()
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("whoami", "error")
        assert (
            call["result_full"]
            == ToolResult.permission_denied(
                "Tool 'whoami' is not enabled for this run."
            ).content
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("context_page", "message"),
        [
            ("datasets", "add evals to this"),
            ("observe", "run evals on it"),
        ],
    )
    async def test_add_evals_routes_to_evaluations_and_runs_dataset_eval_tool(
        self, falcon_context, conversation, context_page, message
    ):
        """'add evals' lands in evaluations mode, where the prompt's dataset
        eval tools must still be callable."""
        eval_tool = registry.get("configure_dataset_evaluation")
        assert eval_tool is not None

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_always_calls(
            "configure_dataset_evaluation", {"dataset_id": "ds-1"}
        )
        send_callback = AsyncMock()

        with patch.object(
            eval_tool,
            "run",
            return_value=ToolResult(content="Evaluation configured."),
        ) as mock_eval_run:
            result = await agent.run(
                message, [], send_callback, context_page=context_page
            )

        assert agent.mode == "evaluations"
        all_names = {t.name for t in agent._all_tools}
        for name in (
            "configure_dataset_evaluation",
            "run_dataset_evals",
            "list_dataset_evaluations",
            "list_datasets",
        ):
            assert name in all_names
        mock_eval_run.assert_called_once()
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == (
            "configure_dataset_evaluation",
            "completed",
        )
        assert "Evaluation configured." in call["result_full"]
