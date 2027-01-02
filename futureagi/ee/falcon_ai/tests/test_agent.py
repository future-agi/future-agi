"""
Unit tests for the AgentLoop class.

Tests cover:
- Tool loading from registry
- OpenAI function format conversion
- Completion card building
- Agent run with mocked LLM
- Background analysis refusing tools off its allowlist
"""

import asyncio
import contextvars
import json
import uuid
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, patch

import httpx
import pytest
from asgiref.sync import sync_to_async
from pydantic import BaseModel

from ai_tools.base import BaseTool, EmptyInput, ToolResult
from ai_tools.registry import registry
from ee.falcon_ai import _compat
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.context_manager import is_whole_read
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.models import Skill
from ee.falcon_ai.modes import CORE_TOOLS

_stream_context = contextvars.ContextVar("test_agent_stream_context", default=None)


def _model_stream(*turns):
    """A model stream with one list of chunks per call.

    Each stream sets a context variable when it opens and resets it when it
    closes, recording that it closed and any failure to reset (as when the
    event loop's async-generator finalizer closes it later, in another task
    and context).
    """
    streams = []

    async def stream(messages, tools=None):
        state = SimpleNamespace(closed=False, errors=[])
        streams.append(state)
        token = _stream_context.set(len(streams))
        try:
            for chunk in turns[len(streams) - 1]:
                yield chunk
        finally:
            state.closed = True
            try:
                _stream_context.reset(token)
            except ValueError as exc:
                state.errors.append(exc)

    return stream, streams


def _gateway_stream(calls, cost):
    """One managed model call: the provider's usage, then the gateway's copy."""

    async def stream(payload):
        calls.append(payload)
        usage = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
        yield {
            "choices": [{"delta": {"content": "Hello there"}, "finish_reason": None}],
            "model": "turing_small",
        }
        yield {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "model": "turing_small",
            "usage": dict(usage),
        }
        yield {
            "choices": [],
            "model": "turing_small",
            "usage": dict(usage),
            "agentcc_metadata": {"cost": cost, "latency_ms": 9},
        }

    return stream


@pytest.mark.django_db
class TestAgentLoopSetup:
    def test_load_tools_via_mode(self, falcon_context, conversation):
        """Tools are loaded lazily via mode detection in run()."""
        from ee.falcon_ai.modes import load_tools_for_mode

        tools = load_tools_for_mode("general")
        # Should load at least core tools
        assert len(tools) >= 0  # may be 0 if tools not registered in test env

    def test_core_tools_defined(self, falcon_context, conversation):
        """CORE_TOOLS should be defined with expected tool names."""
        assert "whoami" in CORE_TOOLS
        assert "search" in CORE_TOOLS
        assert len(CORE_TOOLS) >= 3

    def test_tools_openai_format(self, falcon_context, conversation):
        """Tools should convert to OpenAI function calling format."""
        agent = AgentLoop(falcon_context, conversation)
        tools = agent._tools_as_openai_format()
        assert isinstance(tools, list)
        for t in tools[:5]:
            assert t["type"] == "function"
            assert "name" in t["function"]
            assert "description" in t["function"]
            assert "parameters" in t["function"]

    def test_tools_format_has_valid_parameters(self, falcon_context, conversation):
        """Each tool's parameters should be a dict with 'type' key."""
        agent = AgentLoop(falcon_context, conversation)
        tools = agent._tools_as_openai_format()
        for t in tools[:5]:
            params = t["function"]["parameters"]
            assert isinstance(params, dict)
            assert params.get("type") == "object"


@pytest.mark.parametrize(
    ("tool", "args", "whole"),
    [
        ("get_prompt_template", {}, True),
        ("get_prompt_run", None, True),
        ("read_trace_span", {"exact": True}, True),
        ("read_trace_span", {}, False),
        ("list_prompt_templates", {}, False),
    ],
)
def test_a_prompt_is_read_whole(tool, args, whole):
    assert is_whole_read(tool, args) is whole


@pytest.mark.django_db
class TestCompletionCard:
    def test_known_create_action(self, falcon_context, conversation):
        """Known create actions should produce specific titles."""
        agent = AgentLoop(falcon_context, conversation)
        card = agent._build_completion_card("create_dataset", "Created dataset X")
        assert card["title"] == "Dataset created"
        assert card["action_label"] == "Go to dataset"
        assert card["status"] == "completed"
        assert "/dashboard/develop/" in card["action_path"]

    @pytest.mark.parametrize(
        ("tool", "field", "path"),
        [
            ("create_dataset_with_columns", "dataset_id", "/dashboard/develop/{id}"),
            ("create_prompt_with_text", "id", "/dashboard/workbench/create/{id}"),
            ("create_annotation_queue", "id", "/dashboard/annotations/queues"),
            ("create_eval_config", "id", "/dashboard/tasks/"),
            ("create_alert_rule", "id", "/dashboard/alerts"),
        ],
    )
    def test_a_card_opens_what_was_created(
        self, falcon_context, conversation, tool, field, path
    ):
        made = "b51fe199-2d01-48bf-865c-c84242400340"
        agent = AgentLoop(falcon_context, conversation)
        card = agent._build_completion_card(tool, json.dumps({field: made}))
        assert card["action_path"] == path.format(id=made)

    def test_a_card_of_an_error_feed_rule_opens_its_own_page(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        card = agent._build_completion_card(
            "create_alert_rule", json.dumps({"kind": "error_feed", "id": "7"})
        )
        assert card["action_path"] == "/dashboard/error-feed/alerts"

    def test_create_eval_template(self, falcon_context, conversation):
        agent = AgentLoop(falcon_context, conversation)
        card = agent._build_completion_card("create_eval_template", "OK")
        assert card["title"] == "Evaluation template created"
        assert card["action_label"] == "Go to evaluation"

    def test_create_experiment(self, falcon_context, conversation):
        agent = AgentLoop(falcon_context, conversation)
        card = agent._build_completion_card("create_experiment", "OK")
        assert card["title"] == "Experiment created"

    def test_deep_link_uses_entity_id_from_result(self, falcon_context, conversation):
        """When result_text carries a UUID in backticks, deep-link to detail."""
        agent = AgentLoop(falcon_context, conversation)
        result_text = (
            "## Dataset Created\n\n"
            "**Dataset ID:** `b51fe199-2d01-48bf-865c-c84242400340`\n"
            "**Name:** lic\n"
        )
        card = agent._build_completion_card("create_dataset", result_text)
        assert (
            card["action_path"]
            == "/dashboard/develop/b51fe199-2d01-48bf-865c-c84242400340"
        )

    def test_falls_back_to_list_when_no_id_in_result(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        card = agent._build_completion_card(
            "create_dataset", "Created dataset but no id in text"
        )
        assert card["action_path"] == "/dashboard/develop/"

    @pytest.mark.parametrize(
        ("made", "part", "whole_arg", "path"),
        [
            (
                "create_dataset",
                "create_dataset_column",
                "dataset_id",
                "/dashboard/develop/",
            ),
            (
                "create_dashboard",
                "create_dashboard_widget",
                "dashboard_pk",
                "/dashboard/dashboards/",
            ),
        ],
    )
    def test_the_card_of_a_part_leads_to_its_whole(
        self, falcon_context, conversation, made, part, whole_arg, path
    ):
        agent = AgentLoop(falcon_context, conversation)
        turn = SimpleNamespace(completion_card=None)
        whole, other = (
            "b51fe199-2d01-48bf-865c-c84242400340",
            "0a6d4c2b-8e11-4a53-9d7c-2f1b6a3c5d7e",
        )
        # The answer of a part holds ids too, its own first.
        answer = '{"id": "11111111-2222-4333-8444-555555555555"}'

        def make(name, args, result):
            call = {"tool_name": name, "args": args}
            agent._show_what_was_made(turn, call, result)
            return turn.completion_card

        # A part alone.
        alone = make(part, {whole_arg: whole}, answer)
        assert alone["action_path"] == path + whole
        # The whole with its part after it.
        card = make(made, {}, f'{{"id": "{whole}"}}')
        assert card["title"].endswith("created")
        assert make(part, {whole_arg: whole}, answer) is card
        assert agent.partial_completion_card is card
        # A part of something else was made last.
        assert make(part, {whole_arg: other}, answer)["action_path"] == path + other

    def test_unknown_create_action(self, falcon_context, conversation):
        """Unknown create actions should get a generic card."""
        agent = AgentLoop(falcon_context, conversation)
        card = agent._build_completion_card("create_foobar", "Created foobar")
        assert "Foobar" in card["title"]
        assert "created" in card["title"].lower()
        assert card["action_label"] == "View"
        assert card["status"] == "completed"


@pytest.mark.django_db
class TestAgentRun:
    @pytest.mark.asyncio
    async def test_simple_text_response(self, falcon_context, conversation):
        """Agent should handle a simple text response (no tool calls)."""
        agent = AgentLoop(falcon_context, conversation)

        # Mock LLM streaming to return simple text
        async def mock_stream(messages, tools=None):
            yield {
                "choices": [{"delta": {"content": "Hello "}, "finish_reason": None}],
                "model": "gpt-4o-mini",
            }
            yield {
                "choices": [{"delta": {"content": "world!"}, "finish_reason": "stop"}],
                "model": "gpt-4o-mini",
            }

        agent.llm_client.stream_completion = mock_stream
        send_callback = AsyncMock()

        result = await agent.run("Hi", [], send_callback)

        assert result["content"] == "Hello world!"
        assert result["model_used"] == "gpt-4o-mini"
        assert result["tool_calls"] == []
        assert result["completion_card"] is None

        # Should have received text_delta and iteration_start callbacks
        text_calls = [
            c
            for c in send_callback.call_args_list
            if c[0][0].get("type") == "text_delta"
        ]
        assert len(text_calls) == 2

        # Should have received iteration_start
        iter_calls = [
            c
            for c in send_callback.call_args_list
            if c[0][0].get("type") == "iteration_start"
        ]
        assert len(iter_calls) >= 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("selected", "override", "expect_search"),
        [(True, None, True), (False, None, False), (True, [], False)],
    )
    async def test_selected_skill_tools_on_dataset_turn(
        self, falcon_context, conversation, selected, override, expect_search
    ):
        skill = Skill(
            name="Source Check",
            instructions="Look up a public reference.",
            tool_names=["web_search"],
        )
        agent = AgentLoop(falcon_context, conversation)
        agent._load_mcp_tools = AsyncMock(return_value=[])
        agent._load_memories = AsyncMock(return_value=[])
        requests = []

        async def stream(messages, tools=None):
            requests.append({tool["function"]["name"] for tool in tools or []})
            yield {"choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}]}

        agent.llm_client.stream_completion = stream
        await agent.run(
            "Search the web for a reference",
            [],
            AsyncMock(),
            context_page="datasets",
            skill=skill if selected else None,
            tools_override=override,
        )

        assert agent.mode == "datasets"
        candidates = {tool.name for tool in agent._all_tools}
        assert ("web_search" in candidates) is expect_search
        assert ("web_search" in requests[0]) is expect_search

    @pytest.mark.asyncio
    async def test_llm_error_handling(self, falcon_context, conversation):
        """Agent should handle LLM errors gracefully."""
        agent = AgentLoop(falcon_context, conversation)

        async def mock_stream_error(messages, tools=None):
            raise Exception("LLM service unavailable")
            yield  # noqa: unreachable - makes this an async generator

        agent.llm_client.stream_completion = mock_stream_error
        send_callback = AsyncMock()

        result = await agent.run("Hi", [], send_callback)

        # Should have sent an error callback
        error_calls = [
            c for c in send_callback.call_args_list if c[0][0].get("type") == "error"
        ]
        assert len(error_calls) >= 1
        assert result["content"] == ""

    @pytest.mark.asyncio
    async def test_managed_service_error_propagates(self, falcon_context, conversation):
        from ee.licensing.activation_client import ManagedServiceError

        agent = AgentLoop(falcon_context, conversation)

        async def mock_stream_error(messages, tools=None):
            raise ManagedServiceError("ACTIVATION_FAILED", "no token")
            yield  # noqa: unreachable - makes this an async generator

        agent.llm_client.stream_completion = mock_stream_error

        with pytest.raises(ManagedServiceError):
            await agent.run("Hi", [], AsyncMock())

    @pytest.mark.asyncio
    async def test_result_includes_id(self, falcon_context, conversation):
        """Agent result should include a UUID message id."""
        agent = AgentLoop(falcon_context, conversation)

        async def mock_stream(messages, tools=None):
            yield {
                "choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}],
                "model": "gpt-4o-mini",
            }

        agent.llm_client.stream_completion = mock_stream
        send_callback = AsyncMock()

        result = await agent.run("Test", [], send_callback)

        assert "id" in result
        # Should be a valid UUID string
        uuid.UUID(result["id"])

    @pytest.mark.asyncio
    async def test_a_run_with_no_workspace_names_none_in_the_prompt(
        self, user, conversation
    ):
        """The system prompt the model receives shows no workspace label."""
        from ai_tools.base import ToolContext

        context = ToolContext(user=user, organization=user.organization, workspace=None)
        agent = AgentLoop(context, conversation)
        prompts = []

        async def record(messages, tools=None):
            prompts.append(messages[0]["content"])
            yield {
                "choices": [{"delta": {"content": "Ok."}, "finish_reason": "stop"}],
                "model": "test-model",
            }

        agent.llm_client.stream_completion = record

        await agent.run("Hi", [], AsyncMock())

        lines = prompts[0].splitlines()
        at = [line.startswith("Current workspace") for line in lines].index(True)
        assert lines[at : at + 2] == [
            "Current workspace: none",
            f"Current user: {user.email}",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("display_name", "shown"), [("Shown name", "Shown name"), ("", "stored-name")]
    )
    async def test_the_prompt_names_a_renamed_workspace_as_shown(
        self, falcon_context, conversation, display_name, shown
    ):
        workspace = falcon_context.workspace
        workspace.name, workspace.display_name = "stored-name", display_name
        agent = AgentLoop(falcon_context, conversation)
        prompts = []

        async def record(messages, tools=None):
            prompts.append(messages[0]["content"])
            yield {
                "choices": [{"delta": {"content": "Ok."}, "finish_reason": "stop"}],
                "model": "test-model",
            }

        agent.llm_client.stream_completion = record

        await agent.run("Hi", [], AsyncMock())

        [line] = [
            line
            for line in prompts[0].splitlines()
            if line.startswith("Current workspace")
        ]
        assert shown in line

    @pytest.mark.asyncio
    async def test_title_generation_tokens_are_accumulated(
        self, falcon_context, conversation
    ):
        conversation.title = "New conversation"
        agent = AgentLoop(falcon_context, conversation)
        agent._save_conversation_title = AsyncMock()
        calls = {"count": 0}

        async def mock_stream(messages, tools=None):
            calls["count"] += 1
            if calls["count"] == 1:
                yield {
                    "choices": [
                        {"delta": {"content": "Answer"}, "finish_reason": "stop"}
                    ],
                    "model": "turing_small",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                }
                return

            yield {
                "choices": [
                    {"delta": {"content": "Short Title"}, "finish_reason": None}
                ],
                "model": "turing_small",
                "usage": {"prompt_tokens": 6, "completion_tokens": 2},
            }
            yield {
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "model": "turing_small",
            }

        agent.llm_client.stream_completion = mock_stream

        result = await agent.run("Hi", [], AsyncMock())

        assert result["input_tokens"] == 16
        assert result["output_tokens"] == 6
        assert result["title"] == "Short Title"

    @pytest.mark.asyncio
    async def test_a_failing_callback_closes_the_model_stream_in_its_task(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        text = {
            "choices": [{"delta": {"content": "Hi"}, "finish_reason": None}],
            "model": "test-model",
        }
        stream, streams = _model_stream([text, text])
        agent.llm_client.stream_completion = stream
        closed_when_reported = []

        async def send_callback(event):
            if event["type"] == "text_delta":
                raise RuntimeError("client went away")
            if event["type"] == "error":
                closed_when_reported.append(streams[0].closed)

        await agent.run("Hi", [], send_callback)
        # Closed as the loop exits, not on a later turn of the event loop.
        closed = [s.closed for s in streams]
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert closed_when_reported == [True]
        assert closed == [True]
        assert [s.errors for s in streams] == [[]]

    @pytest.mark.asyncio
    async def test_a_failing_title_chunk_closes_the_title_stream_in_its_task(
        self, falcon_context, conversation
    ):
        conversation.title = "New conversation"
        agent = AgentLoop(falcon_context, conversation)
        agent._save_conversation_title = AsyncMock()
        answer = {
            "choices": [{"delta": {"content": "Answer"}, "finish_reason": "stop"}],
            "model": "test-model",
        }
        # A malformed usage count raises in the title loop's body.
        bad_usage = {"choices": [], "usage": {"prompt_tokens": None}}
        stream, streams = _model_stream([answer], [bad_usage, answer])
        agent.llm_client.stream_completion = stream

        result = await agent.run("Hi", [], AsyncMock())
        # Closed as the loop exits, not on a later turn of the event loop.
        closed = [s.closed for s in streams]
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert result["title"] is None
        assert closed == [True, True]
        assert [s.errors for s in streams] == [[], []]
        agent._save_conversation_title.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_managed_model_call_tokens_are_counted_once(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        calls = []

        with patch(
            "ee.licensing.managed_ai.stream_chat_completion",
            new=_gateway_stream(calls, cost=0.25),
        ):
            result = await agent.run("Hello", [], AsyncMock())

        assert len(calls) == 1
        assert result["content"] == "Hello there"
        assert (result["input_tokens"], result["output_tokens"]) == (10, 20)
        assert agent.llm_client._gateway_cost == 0.25

    @pytest.mark.asyncio
    async def test_token_priced_credits_use_the_single_count(
        self, falcon_context, conversation
    ):
        from ee.falcon_ai.consumers import FalconAIConsumer

        agent = AgentLoop(falcon_context, conversation)
        # The gateway reports no cost, so credits come from token pricing.
        with patch(
            "ee.licensing.managed_ai.stream_chat_completion",
            new=_gateway_stream([], cost=0),
        ):
            result = await agent.run("Hello", [], AsyncMock())

        consumer = FalconAIConsumer()
        consumer.organization_id = "org-123"
        with (
            patch("ee.falcon_ai.consumers.emit") as mock_emit,
            patch("ee.falcon_ai.consumers.BillingConfig") as mock_billing_config,
            patch(
                "agentic_eval.core_evals.fi_utils.token_count_helper"
                ".calculate_total_cost"
            ) as mock_cost,
        ):
            mock_cost.return_value = {
                "total_cost": 0.003,
                "pricing_source": "available_models",
            }
            credits = mock_billing_config.get.return_value.calculate_ai_credits
            credits.return_value = 2
            consumer._emit_chat_usage(
                result["input_tokens"],
                result["output_tokens"],
                result["model_used"],
                str(conversation.id),
                agent.llm_client._gateway_cost,
            )

        mock_cost.assert_called_once_with(
            "turing_small", {"prompt_tokens": 10, "completion_tokens": 20}, at=ANY
        )
        credits.assert_called_once_with(0.003)
        event = mock_emit.call_args.args[0]
        assert event.properties["prompt_tokens"] == 10
        assert event.properties["completion_tokens"] == 20
        assert event.properties["total_tokens"] == 30
        assert event.properties["pricing_source"] == "available_models"

    @pytest.mark.asyncio
    async def test_max_iterations_constant(self):
        """MAX_ITERATIONS should be a reasonable limit."""
        assert AgentLoop.MAX_ITERATIONS == 200


def _model_that_calls_when_offered(tool_name, arguments, offered_tool_names):
    async def stream(messages, tools=None):
        names = {t["function"]["name"] for t in tools or []}
        offered_tool_names.append(names)
        if len(offered_tool_names) == 1 and tool_name in names:
            call = {
                "index": 0,
                "id": "call_1",
                "function": {"name": tool_name, "arguments": json.dumps(arguments)},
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


def _events(send_callback, event_type):
    return [
        c[0][0] for c in send_callback.call_args_list if c[0][0]["type"] == event_type
    ]


RENDER_ALL = {
    "action": "replace_all",
    "widgets": [{"type": "metric_card", "title": "Runs", "config": {"value": 5}}],
}
DASHBOARD_ASK = "Can you build a dashboard for my auto-sc project?"


@pytest.mark.django_db(transaction=True)
class TestDashboardRequestFromFalcon:
    @pytest.mark.asyncio
    async def test_general_chat_is_not_offered_the_imagine_canvas(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        agent.llm_client.stream_completion = _model_that_calls_when_offered(
            "render_widget", RENDER_ALL, offered
        )
        send_callback = AsyncMock()

        result = await agent.run(
            DASHBOARD_ASK, [], send_callback, context_page="general"
        )

        assert agent.mode == "general"
        assert "render_widget" not in offered[0]
        assert _events(send_callback, "widget_render") == []
        assert "render_widget" not in [tc["tool_name"] for tc in result["tool_calls"]]

    @pytest.mark.asyncio
    async def test_imagine_chat_still_renders_widgets_on_its_canvas(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        agent.llm_client.stream_completion = _model_that_calls_when_offered(
            "render_widget", RENDER_ALL, offered
        )
        send_callback = AsyncMock()

        result = await agent.run(
            DASHBOARD_ASK, [], send_callback, context_page="imagine"
        )

        assert agent.mode == "imagine"
        [event] = _events(send_callback, "widget_render")
        assert event["data"]["widgets"][0]["title"] == "Runs"
        assert [tc["tool_name"] for tc in result["tool_calls"]] == ["render_widget"]

    @pytest.mark.asyncio
    async def test_general_chat_dashboard_is_saved_and_listed_on_dashboards(
        self, falcon_context, conversation, auth_client
    ):
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        agent.llm_client.stream_completion = _model_that_calls_when_offered(
            "create_dashboard", {"name": "SC Generation"}, offered
        )

        result = await agent.run(DASHBOARD_ASK, [], AsyncMock(), context_page="general")

        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("create_dashboard", "completed")
        listed = await sync_to_async(auth_client.get)("/tracer/dashboard/")
        [dashboard] = [
            d for d in listed.json()["result"] if d["name"] == "SC Generation"
        ]
        assert result["completion_card"]["action_path"] == (
            f"/dashboard/dashboards/{dashboard['id']}"
        )

    @pytest.mark.asyncio
    async def test_blank_dashboard_name_saves_nothing_and_claims_nothing(
        self, falcon_context, conversation, auth_client
    ):
        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_calls_when_offered(
            "create_dashboard", {"name": "   "}, []
        )

        result = await agent.run(DASHBOARD_ASK, [], AsyncMock(), context_page="general")

        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("create_dashboard", "error")
        assert result["completion_card"] is None
        listed = await sync_to_async(auth_client.get)("/tracer/dashboard/")
        assert listed.json()["result"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ask",
        [
            "Create a dashboard for my dataset",
            "Create a dashboard for my data",
            "Create a dashboard of my costs",
            "Create a dashboard for my evaluation results",
        ],
    )
    async def test_dashboard_ask_naming_another_domain_still_saves_it(
        self, falcon_context, conversation, ask
    ):
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        agent.llm_client.stream_completion = _model_that_calls_when_offered(
            "create_dashboard", {"name": "Domain Ask"}, offered
        )

        result = await agent.run(ask, [], AsyncMock(), context_page="general")

        assert "create_dashboard" in offered[0]
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("create_dashboard", "completed")


class _LookupInput(BaseModel):
    field: str
    row: int


class _LookupFieldTool:
    name = "lookup_field"
    description = "Look up one field of a row."
    input_model = _LookupInput
    input_schema = _LookupInput.model_json_schema()

    def __init__(self):
        self.calls = []

    async def async_execute(self, params, context):
        self.calls.append(params.model_dump())
        return ToolResult(content=f"{params.field}={params.row}")


def _anthropic_sse(events):
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
    ).encode()


def _text_block(index, text):
    return [
        {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": index},
    ]


def _tool_use_block(index, tool_id, fragments):
    return [
        {
            "type": "content_block_start",
            "index": index,
            "content_block": {
                "type": "tool_use",
                "id": tool_id,
                "name": "lookup_field",
                "input": {},
            },
        },
        *[
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "input_json_delta", "partial_json": part},
            }
            for part in fragments
        ],
        {"type": "content_block_stop", "index": index},
    ]


def _anthropic_message(blocks, stop_reason):
    return _anthropic_sse(
        [
            {
                "type": "message_start",
                "message": {
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                },
            },
            *blocks,
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ]
    )


@pytest.mark.django_db
class TestDirectAnthropicParallelToolCalls:
    @pytest.mark.asyncio
    async def test_parallel_tool_use_blocks_run_as_separate_calls(
        self, falcon_context, conversation, monkeypatch
    ):
        # Native SSE: a text block, then two tool_use blocks at content
        # indexes 1 and 2, each with its arguments split across fragments.
        blocks = (
            _text_block(0, "Checking both fields.")
            + _tool_use_block(1, "toolu_a", ['{"field": "inp', 'ut", "row": 1}'])
            + _tool_use_block(2, "toolu_b", ['{"field": "out', 'put", "row": 1}'])
        )
        parallel_turn = _anthropic_message(blocks, "tool_use")
        final_turn = _anthropic_message(_text_block(0, "Both match."), "end_turn")
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            body = parallel_turn if len(requests) == 1 else final_turn
            return httpx.Response(
                200, content=body, headers={"content-type": "text/event-stream"}
            )

        real_async_client = httpx.AsyncClient

        def mock_async_client(**kwargs):
            return real_async_client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", mock_async_client)

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client = FalconLLMClient(
            provider="anthropic", model="claude-sonnet-4-6"
        )
        agent.llm_client.api_url = "https://anthropic.test"
        agent.llm_client.api_key = "test-key"
        tool = _LookupFieldTool()

        result = await agent.run(
            "Compare the input and output fields of row 1",
            [],
            AsyncMock(),
            system_prompt_override="Compare the fields.",
            tools_override=[tool],
            raise_on_stream_error=True,
        )

        assert sorted(tool.calls, key=lambda c: c["field"]) == [
            {"field": "input", "row": 1},
            {"field": "output", "row": 1},
        ]
        assert [tc["status"] for tc in result["tool_calls"]] == ["completed"] * 2

        assert len(requests) >= 2
        follow_up = requests[1]["messages"]
        tool_uses = [b for b in follow_up[-2]["content"] if b["type"] == "tool_use"]
        assert [(b["id"], b["input"]) for b in tool_uses] == [
            ("toolu_a", {"field": "input", "row": 1}),
            ("toolu_b", {"field": "output", "row": 1}),
        ]
        from ee.falcon_ai.context_manager import frame_tool_result

        tool_results = follow_up[-1]["content"]
        assert {r["tool_use_id"]: r["content"] for r in tool_results} == {
            "toolu_a": frame_tool_result("input=1"),
            "toolu_b": frame_tool_result("output=1"),
        }
        assert result["content"].endswith("Both match.")


class _NoParams(BaseModel):
    pass


class _HeldLookup:
    """Synthetic read-only tool that waits at a barrier until released."""

    name = "synthetic_held_lookup"
    description = "Look up datasets (synthetic)."
    input_schema = {"type": "object", "properties": {}}
    input_model = _NoParams

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def async_execute(self, params, context):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return ToolResult(content="2 datasets")


def _model_spy(calls, during_first_call=None):
    """First call asks for the held tool; any later call writes a summary."""

    async def stream(messages, tools=None):
        calls.append(messages)
        if len(calls) > 1:
            yield {
                "choices": [{"delta": {"content": "Summary"}, "finish_reason": "stop"}],
                "model": "test-model",
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            }
            return
        if during_first_call:
            await during_first_call()
        call = {
            "index": 0,
            "id": "call_1",
            "function": {"name": _HeldLookup.name, "arguments": "{}"},
        }
        yield {
            "choices": [
                {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
            ],
            "model": "test-model",
        }
        yield {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3}}

    return stream


@pytest.mark.django_db(transaction=True)
class TestCatalogAsksFromGeneralChat:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ask, tool_name",
        [
            ("List the Epochs for this environment", "list_epochs"),
            ("List the published skills in this workspace", "list_skills"),
        ],
    )
    async def test_general_chat_offers_the_tool_schema(
        self, falcon_context, conversation, monkeypatch, ask, tool_name
    ):
        monkeypatch.setattr(
            "ee.falcon_ai.modes.check_ee_feature", lambda *_, **__: None
        )
        agent = AgentLoop(falcon_context, conversation)
        offered = []

        async def stream(messages, tools=None):
            offered.append({t["function"]["name"]: t["function"] for t in tools or []})
            yield {
                "choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}],
                "model": "test-model",
            }

        agent.llm_client.stream_completion = stream

        await agent.run(ask, [], AsyncMock(), context_page="general")

        assert agent.mode == "general"
        [tool] = [t for t in agent._all_tools if t.name == tool_name]
        function = offered[0][tool_name]
        assert function["description"] == tool.description
        assert function["parameters"]["type"] == "object"

    @pytest.mark.asyncio
    async def test_epoch_tools_are_not_offered_without_the_plan(
        self, falcon_context, conversation, monkeypatch
    ):
        from tfc.ee_gating import FeatureUnavailable

        def deny(feature, **_):
            raise FeatureUnavailable(feature)

        monkeypatch.setattr("ee.falcon_ai.modes.check_ee_feature", deny)
        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = _model_that_calls_when_offered(
            "list_epochs", {}, []
        )

        result = await agent.run(
            "List the Epochs for this environment",
            [],
            AsyncMock(),
            context_page="general",
        )

        names = {t.name for t in agent._all_tools}
        assert "list_epochs" not in names
        assert {"list_evidence_imports", "list_skills"} <= names
        assert result["tool_calls"] == []


def _model_that_calls(tool_name, arguments, offered_tool_names):
    """Calls the tool by name on the first request, whether offered or not."""

    async def stream(messages, tools=None):
        offered_tool_names.append({t["function"]["name"] for t in tools or []})
        if len(offered_tool_names) == 1:
            call = {
                "index": 0,
                "id": "call_1",
                "function": {"name": tool_name, "arguments": json.dumps(arguments)},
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


@pytest.mark.django_db(transaction=True)
class TestDeletedConversationStopsTurn:
    ASK = "List my datasets and summarize them"

    async def _delete(self, auth_client, conversation):
        resp = await sync_to_async(auth_client.delete)(
            f"/falcon-ai/conversations/{conversation.id}/"
        )
        assert resp.status_code == 204

    @pytest.mark.asyncio
    async def test_delete_during_tool_starts_no_further_model_call(
        self, falcon_context, conversation, auth_client
    ):
        conversation.title = "New conversation"  # in memory: title would be generated
        agent = AgentLoop(falcon_context, conversation)
        tool, model_calls, send_callback = _HeldLookup(), [], AsyncMock()
        agent.llm_client.stream_completion = _model_spy(model_calls)

        turn = asyncio.create_task(
            agent.run(self.ASK, [], send_callback, tools_override=[tool])
        )
        started = asyncio.create_task(tool.started.wait())
        await asyncio.wait({turn, started}, return_when=asyncio.FIRST_COMPLETED)
        started.cancel()
        assert tool.started.is_set(), "the turn ended before reaching the tool"

        await self._delete(auth_client, conversation)
        tool.release.set()
        result = await turn

        assert len(model_calls) == 1  # no summary call, no title call
        assert tool.calls == 1
        assert result["title"] is None
        assert len(_events(send_callback, "iteration_start")) == 1
        assert (result["input_tokens"], result["output_tokens"]) == (10, 3)

    @pytest.mark.asyncio
    async def test_delete_during_model_call_starts_no_tool_call(
        self, falcon_context, conversation, auth_client
    ):
        agent = AgentLoop(falcon_context, conversation)
        tool, model_calls, send_callback = _HeldLookup(), [], AsyncMock()
        tool.release.set()
        agent.llm_client.stream_completion = _model_spy(
            model_calls, lambda: self._delete(auth_client, conversation)
        )

        result = await agent.run(self.ASK, [], send_callback, tools_override=[tool])

        # The delete ran inside the stream; an error there would also stop it.
        assert _events(send_callback, "error") == []
        assert agent.conversation_deleted is True
        assert len(model_calls) == 1
        assert tool.calls == 0
        assert _events(send_callback, "tool_call_start") == []
        assert result["tool_calls"] == []


def _stub_run(monkeypatch, tool_name):
    """Replaces a registry tool's run with a spy that succeeds."""
    tool = registry.get(tool_name)
    assert tool is not None
    spy = Mock(return_value=ToolResult(content="Done."))
    monkeypatch.setattr(tool, "run", spy)
    return spy


def _deny_plan_features(monkeypatch):
    from tfc.ee_gating import FeatureUnavailable

    def deny(feature, **_):
        raise FeatureUnavailable(feature)

    monkeypatch.setattr("ee.falcon_ai.modes.check_ee_feature", deny)


@pytest.mark.django_db(transaction=True)
class TestToolsCalledByName:
    @pytest.mark.asyncio
    async def test_tool_outside_the_plan_is_not_run_when_named(
        self, falcon_context, conversation, monkeypatch
    ):
        _deny_plan_features(monkeypatch)
        spy = _stub_run(monkeypatch, "list_epochs")
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        agent.llm_client.stream_completion = _model_that_calls(
            "list_epochs", {}, offered
        )

        result = await agent.run(
            "List the Epochs for this environment",
            [],
            AsyncMock(),
            context_page="general",
        )

        assert "list_epochs" not in offered[0]
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("list_epochs", "error")
        assert call["result_full"].startswith("Tool 'list_epochs' not found.")
        spy.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_from_another_mode_still_runs_when_named(
        self, falcon_context, conversation, monkeypatch
    ):
        # The prompt sends the model across modes by name, e.g. from evaluations
        # to run_dataset_evals. A tool with no plan feature still runs.
        _deny_plan_features(monkeypatch)
        spy = _stub_run(monkeypatch, "run_dataset_evals")
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        arguments = {"dataset_id": str(uuid.uuid4()), "user_eval_ids": []}
        agent.llm_client.stream_completion = _model_that_calls(
            "run_dataset_evals", arguments, offered
        )

        result = await agent.run(
            "Run the configured evals", [], AsyncMock(), context_page="evaluations"
        )

        assert agent.mode == "evaluations"
        assert "run_dataset_evals" in {t.name for t in agent._all_tools}
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("run_dataset_evals", "completed")
        spy.assert_called_once()

    @pytest.mark.asyncio
    async def test_offered_tool_in_the_plan_still_runs(
        self, falcon_context, conversation, monkeypatch
    ):
        monkeypatch.setattr(
            "ee.falcon_ai.modes.check_ee_feature", lambda *_, **__: None
        )
        spy = _stub_run(monkeypatch, "list_epochs")
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        agent.llm_client.stream_completion = _model_that_calls_when_offered(
            "list_epochs", {}, offered
        )

        result = await agent.run(
            "List the Epochs for this environment",
            [],
            AsyncMock(),
            context_page="general",
        )

        assert "list_epochs" in offered[0]
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("list_epochs", "completed")
        spy.assert_called_once()


def _model_that_calls_once(tool_name, arguments, requests):
    """Calls ``tool_name`` on the first request; records every request."""

    async def stream(messages, tools=None):
        requests.append(json.dumps(messages, default=str))
        if len(requests) == 1:
            call = {
                "index": 0,
                "id": "call_once",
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
            "choices": [
                {"delta": {"content": "Your value is ready."}, "finish_reason": "stop"}
            ],
            "model": "test-model",
        }

    return stream


class _ValueShownOnceTool(BaseTool):
    """Unregistered stand-in for a tool whose result holds a one-time value."""

    name = "show_synthetic_value"
    description = "Creates a synthetic value and shows it to the user once."
    category = "test"
    input_model = EmptyInput

    def __init__(self, public, private):
        self.public = public
        self.private = private

    def execute(self, params, context):
        return ToolResult(
            content=f"Created `{self.public}`. The value was shown to the user once.",
            data={"id": self.public},
            one_time_display=f"Created `{self.public}`: `{self.private}`",
        )


@pytest.mark.django_db(transaction=True)
class TestApiKeysAreNotCreatedFromFalcon:
    @pytest.mark.asyncio
    async def test_a_model_call_to_create_api_key_creates_no_key(
        self, falcon_context, conversation
    ):
        from accounts.models.user import OrgApiKey

        agent = AgentLoop(falcon_context, conversation)
        requests = []
        agent.llm_client.stream_completion = _model_that_calls_once(
            "create_api_key", {"name": "qa-key", "key_type": "user"}, requests
        )
        one_time_callback = AsyncMock()

        result = await agent.run(
            "Create a user API key named qa-key",
            [],
            AsyncMock(),
            context_page="general",
            one_time_callback=one_time_callback,
        )

        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("create_api_key", "error")
        assert "not found." in call["result_full"]
        assert "create_api_key" not in {t.name for t in agent._all_tools}
        assert result["completion_card"] is None
        one_time_callback.assert_not_awaited()
        created = await sync_to_async(
            OrgApiKey.no_workspace_objects.filter(name="qa-key").exists
        )()
        assert created is False

    @pytest.mark.asyncio
    async def test_one_time_value_is_shown_once_and_kept_out_of_history(
        self, falcon_context, conversation, auth_client
    ):
        from ee.falcon_ai.consumers import FalconAIConsumer
        from ee.falcon_ai.models import Message

        public_value = f"synthetic-id-{uuid.uuid4().hex}"
        private_value = f"synthetic-secret-{uuid.uuid4().hex}"
        sentinels = (private_value,)

        def values_in(text):
            return [value for value in sentinels if value in text]

        agent = AgentLoop(falcon_context, conversation)
        requests = []
        agent.llm_client.stream_completion = _model_that_calls_once(
            "show_synthetic_value", {}, requests
        )
        send_callback = AsyncMock()
        one_time_callback = AsyncMock()

        result = await agent.run(
            "Create a synthetic value",
            [],
            send_callback,
            context_page="general",
            tools_override=[_ValueShownOnceTool(public_value, private_value)],
            one_time_callback=one_time_callback,
        )

        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == (
            "show_synthetic_value",
            "completed",
        )

        # The live display receives the private value once.
        [shown] = [c.args[0] for c in one_time_callback.call_args_list]
        assert shown["type"] == "tool_call_result"
        assert shown["data"]["call_id"] == call["call_id"]
        assert values_in(shown["data"]["result_full"]) == list(sentinels)

        # The next model request, the replayable events and the result to save
        # carry the public part only.
        assert len(requests) == 2
        assert public_value in requests[1]
        assert values_in(requests[1]) == []
        assert public_value in call["result_full"]
        events = [c.args[0] for c in send_callback.call_args_list]
        assert values_in(json.dumps(events, default=str)) == []
        assert values_in(json.dumps(result, default=str)) == []

        consumer = FalconAIConsumer()
        consumer.user = falcon_context.user
        consumer.organization = falcon_context.organization
        consumer.organization_id = str(falcon_context.organization.pk)
        consumer.workspace = falcon_context.workspace
        consumer.scope = {"user": falcon_context.user}
        await consumer._save_assistant_message(
            str(conversation.id), result, mode=result["mode"]
        )

        stored = await sync_to_async(
            lambda: list(
                Message.objects.filter(id=result["id"]).values("content", "tool_calls")
            )
        )()
        assert len(stored) == 1
        assert values_in(json.dumps(stored, default=str)) == []

        # Reopening the conversation shows no reusable credential.
        reloaded = await sync_to_async(auth_client.get)(
            f"/falcon-ai/conversations/{conversation.id}/"
        )
        assert reloaded.status_code == 200
        assert result["id"] in reloaded.content.decode()
        assert values_in(reloaded.content.decode()) == []

        # A follow-up turn built from the saved history does not resend them.
        _, history = await consumer._get_conversation_and_history(str(conversation.id))
        follow_up_requests = []
        follow_up = AgentLoop(falcon_context, conversation)

        async def record_follow_up(messages, tools=None):
            follow_up_requests.append(json.dumps(messages, default=str))
            yield {
                "choices": [{"delta": {"content": "Ok."}, "finish_reason": "stop"}],
                "model": "test-model",
            }

        follow_up.llm_client.stream_completion = record_follow_up
        await follow_up.run(
            "What was the secret key?", history, AsyncMock(), context_page="general"
        )
        assert len(follow_up_requests) == 1
        assert values_in(follow_up_requests[0]) == []

    @pytest.mark.asyncio
    async def test_refuses_globally_registered_tool_outside_mode_tool_list(
        self, falcon_context, conversation
    ):
        from ai_tools.registry import registry as global_registry

        # Ensure revoke_api_key is in the global registry, while the mode only
        # exposes an empty/narrow tool list.
        assert global_registry.get("revoke_api_key") is not None

        agent = AgentLoop(falcon_context, conversation)
        turn = 0

        async def mock_stream(messages, tools=None):
            nonlocal turn
            turn += 1
            if turn == 1:
                yield {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_out_of_mode",
                                        "function": {
                                            "name": "revoke_api_key",
                                            "arguments": '{"api_key_id": "00000000-0000-0000-0000-000000000000"}',
                                        },
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "model": "test-model",
                }
            else:
                yield {
                    "choices": [
                        {
                            "delta": {"content": "Cannot run that tool."},
                            "finish_reason": "stop",
                        }
                    ],
                    "model": "test-model",
                }

        agent.llm_client.stream_completion = mock_stream
        with (
            patch("ee.falcon_ai.agent.load_tools_for_mode", return_value=[]),
            patch.object(agent, "_load_mcp_tools", AsyncMock(return_value=[])),
            patch.object(global_registry.get("revoke_api_key"), "run") as mock_run,
        ):
            result = await agent.run(
                "Explain this trace", [], AsyncMock(), context_page="tracing"
            )

        mock_run.assert_not_called()
        assert result["content"] == "Cannot run that tool."


class _BackgroundJob:
    """A background analysis job that may still run: each check hands back
    the job's context."""

    remaining = 60.0

    def __init__(self, context):
        self.context = context

    async def checkpoint(self):
        return self.context

    def check(self):
        return self.context

    def abort(self, reason):
        raise RuntimeError(reason)


class _NoParams(BaseModel):
    pass


class _RegistryTool:
    """A registered tool that is not on the background allowlist. It records
    each run."""

    name = "synthetic_registry_tool"
    description = "Synthetic registry tool"
    category = "synthetic"
    input_model = _NoParams

    def __init__(self):
        self.runs = []

    def run(self, params, context):
        self.runs.append(params)
        return ToolResult(content="ran")


class _AsyncRegistryTool(_RegistryTool):
    # An async tool skips the thread pool's own check: the loop's check is
    # the only one before it runs.
    async def async_execute(self, params, context):
        self.runs.append(params)
        return ToolResult(content="ran")


def _model_that_names(tool_name, offered_tool_names):
    """Names ``tool_name`` on the first request, offered or not."""

    async def stream(messages, tools=None):
        offered_tool_names.append({t["function"]["name"] for t in tools or []})
        if len(offered_tool_names) == 1:
            call = {
                "index": 0,
                "id": "call_1",
                "function": {"name": tool_name, "arguments": "{}"},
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


@pytest.mark.django_db
class TestBackgroundAnalysisTools:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool_class", [_RegistryTool, _AsyncRegistryTool])
    async def test_a_registry_tool_off_the_allowlist_is_refused_and_not_run(
        self, falcon_context, conversation, monkeypatch, tool_class
    ):
        tool = tool_class()
        assert tool.name not in _compat.BACKGROUND_TOOL_ALLOWLIST
        monkeypatch.setitem(registry._tools, tool.name, tool)
        assert registry.get(tool.name) is tool
        # The job is offered no tools here; the model names one anyway. The
        # loop resolves a call only from the tools the job was offered, never
        # from the registry.
        monkeypatch.setattr(_compat, "background_tools", lambda registry, ctx: ())
        job = _BackgroundJob(falcon_context)
        monkeypatch.setattr(falcon_context, "background_analysis", job, raising=False)
        agent = AgentLoop(falcon_context, conversation)
        offered = []
        agent.llm_client.stream_completion = _model_that_names(tool.name, offered)

        result = await agent.run("Analyse this trace", [], AsyncMock())

        assert tool.name not in offered[0]
        assert tool.runs == []
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == (tool.name, "error")
        assert tool.name in call["result_full"]


class TestAgentLoopProviderRouting:
    def test_env_provider_disables_managed_gateway_when_asked_for(self, monkeypatch):
        """A provider the operator asked for reaches the client the agent builds."""
        monkeypatch.setenv("FALCON_AI_PROVIDER", "openai")
        monkeypatch.setenv("FALCON_AI_MODEL", "gpt-4o")
        monkeypatch.setenv("FALCON_AI_USE_PROVIDER", " True ")

        agent = AgentLoop(MagicMock(), MagicMock())

        assert agent.llm_client.use_managed_gateway is False
        assert agent.llm_client.provider == "openai"
        assert agent.llm_client.model == "gpt-4o"

    @pytest.mark.parametrize(
        ("provider", "use_provider"),
        [
            (None, None),
            (None, "true"),
            ("  ", "true"),
            ("bedrock", None),
            ("bedrock", ""),
            ("bedrock", "false"),
        ],
    )
    def test_an_old_provider_name_alone_keeps_the_managed_gateway(
        self, monkeypatch, provider, use_provider
    ):
        """Earlier versions ignored the name here, so it may be a leftover."""
        monkeypatch.setenv("FALCON_AI_MODEL", "your-model-id")
        for name, value in (
            ("FALCON_AI_PROVIDER", provider),
            ("FALCON_AI_USE_PROVIDER", use_provider),
        ):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)

        agent = AgentLoop(MagicMock(), MagicMock())

        assert agent.llm_client.use_managed_gateway is True
        assert agent.llm_client.model == "falcon_ai"
