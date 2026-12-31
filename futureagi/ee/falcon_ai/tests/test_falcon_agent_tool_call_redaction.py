"""Behavioral tests for redacting tool-call parameters in AgentLoop."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync

from ee.falcon_ai.agent import AgentLoop


class _FakeTool:
    name = "connect_agent"
    description = "Connect an agent with runtime environment values"
    category = "general"

    def __init__(self, captured_args: list[dict]):
        self._captured_args = captured_args
        self.input_schema = {"type": "object", "properties": {}}

    def to_openai_tool(self):
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {"type": "object", "properties": {}},
            },
        }


def test_agent_loop_redacts_env_and_secret_values_in_stream_and_history():
    captured_exec_args: list[dict] = []
    fake_tool = _FakeTool(captured_exec_args)

    first_turn_chunks = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {
                                    "name": "connect_agent",
                                    "arguments": json.dumps(
                                        {
                                            "agent_id": "agent-123",
                                            "env_values": {
                                                "OPENAI_API_KEY": "sk-live-secret-999"
                                            },
                                            "secret_values": {
                                                "DB_PASSWORD": "super-secret-password"
                                            },
                                        }
                                    ),
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }
    ]
    second_turn_chunks = [
        {
            "choices": [
                {
                    "delta": {"content": "Connected."},
                    "finish_reason": "stop",
                }
            ]
        }
    ]

    turn_iter = iter([first_turn_chunks, second_turn_chunks])

    async def _fake_stream(_messages, _tools=None):
        for chunk in next(turn_iter):
            yield chunk

    tool_context = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1", name="Default"),
        user=SimpleNamespace(id="user-1", email="user@example.com"),
        background_analysis=None,
        require_foreground_execution=lambda: None,
    )
    conversation = SimpleNamespace(
        id="conv-1",
        title="Existing",
        context_summary="",
        metadata={},
    )

    agent = AgentLoop.__new__(AgentLoop)
    agent.tool_context = tool_context
    agent.conversation = conversation
    agent.workspace_check = None
    agent.usage_check = None
    agent.workspace_ended = False
    agent._budget_paused = False
    agent.model_used = ""
    agent.llm_client = SimpleNamespace(
        stream_with_retry=_fake_stream,
        _simple_input_tokens=0,
        _simple_output_tokens=0,
    )
    agent.prompt_builder = MagicMock()
    agent.context_manager = SimpleNamespace(
        compact_if_needed=AsyncMock(return_value=(conversation, [])),
        prepare_messages=lambda sys_p, hist, msg, **_kw: [
            {"role": "system", "content": sys_p},
            {"role": "user", "content": msg},
        ],
        truncate_messages=lambda msgs: msgs,
        truncate_result=lambda text, max_chars=None: text,
        MAX_EXACT_RESULT_CHARS=100_000,
        estimate_messages_tokens=lambda _msgs: 10,
        estimate_tools_tokens=lambda _tools: 10,
        MAX_PROMPT_TOKENS=100_000,
    )
    agent.tools = []
    agent._all_tools = []
    agent.mode = "general"
    agent.total_input_tokens = 0
    agent.total_output_tokens = 0
    agent._cached_openai_tools = None
    agent._budget_warned = False
    agent.partial_content = ""
    agent.final_turn_content = ""
    agent.partial_tool_calls = []
    agent.assistant_message_id = None
    agent.conversation_deleted = False
    agent._pending_dataset_appends = {}
    agent._confirmed_destructive_calls = set()
    agent._pending_destructive_confirmations = []
    agent._pending_refused_access_changes = []
    agent._pending_updates = None
    agent._conversation_deleted = AsyncMock(return_value=False)
    agent._recheck_workspace_access = AsyncMock(return_value=True)
    agent._workspace_refusal = AsyncMock(return_value=None)
    agent._read_pending_refused_access_changes = MagicMock(return_value=[])
    agent._read_pending_destructive_confirmations = MagicMock(return_value=[])
    agent._write_pending_refused_access_changes = AsyncMock()
    agent._write_pending_destructive_confirmations = AsyncMock()

    async def _fake_dispatch_builtin_tool(_tool, _tool_name, args):
        captured_exec_args.append(dict(args))
        return '{"ok": true}', False, None

    agent._dispatch_builtin_tool = _fake_dispatch_builtin_tool

    sent_events: list[dict] = []

    async def _send_cb(event: dict):
        sent_events.append(event)

    with (
        patch(
            "ee.falcon_ai._compat.analysis_transport_scope",
            return_value=nullcontext(),
        ),
        patch("ee.falcon_ai._compat.current_guard", return_value=None),
        patch("ee.falcon_ai._compat.background_tool_denial", return_value=None),
        patch("ee.falcon_ai.agent.summary_has_stored_content", return_value=False),
        patch("ee.falcon_ai.agent.detect_mode", return_value="general"),
        patch(
            "ee.falcon_ai.agent.filter_tools_for_message",
            side_effect=lambda tools, *_a, **_kw: list(tools),
        ),
        patch("ee.falcon_ai.agent.is_access_change_tool", return_value=False),
        patch(
            "ee.falcon_ai.agent.frame_tool_result", side_effect=lambda text, **_kw: text
        ),
    ):
        result = async_to_sync(agent.run)(
            "connect my agent",
            [],
            _send_cb,
            system_prompt_override="Test prompt",
            tools_override=[fake_tool],
        )

    assert len(captured_exec_args) == 1
    assert captured_exec_args[0]["env_values"]["OPENAI_API_KEY"] == "sk-live-secret-999"
    assert (
        captured_exec_args[0]["secret_values"]["DB_PASSWORD"] == "super-secret-password"
    )

    start_events = [e for e in sent_events if e.get("type") == "tool_call_start"]
    assert len(start_events) == 1
    streamed_params = start_events[0]["data"]["params"]
    assert streamed_params["agent_id"] == "agent-123"
    assert "sk-live-secret-999" not in json.dumps(streamed_params)
    assert "super-secret-password" not in json.dumps(streamed_params)

    stored_calls = result.get("tool_calls", [])
    assert len(stored_calls) == 1
    stored_params = stored_calls[0]["params"]
    assert stored_params["agent_id"] == "agent-123"
    assert "sk-live-secret-999" not in json.dumps(stored_params)
    assert "super-secret-password" not in json.dumps(stored_params)


class _DestructiveFakeTool(_FakeTool):
    name = "rotate_agent_credentials"
    destructive = True


def test_agent_loop_redacts_secret_values_in_confirmation_prompt_and_metadata():
    captured_exec_args: list[dict] = []
    fake_tool = _DestructiveFakeTool(captured_exec_args)
    secret_args = {
        "agent_id": "agent-123",
        "secret_values": {"DB_PASSWORD": "x-secret-db-pass"},
    }

    def _tool_turn(args_dict: dict):
        return [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_confirm_1",
                                    "function": {
                                        "name": fake_tool.name,
                                        "arguments": json.dumps(args_dict),
                                    },
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        ]

    done_turn = [
        {
            "choices": [
                {
                    "delta": {"content": "Rotated."},
                    "finish_reason": "stop",
                }
            ]
        }
    ]

    def _build_agent(conversation, turns):
        turn_iter = iter(turns)

        async def _fake_stream(_messages, _tools=None):
            for chunk in next(turn_iter):
                yield chunk

        agent = AgentLoop.__new__(AgentLoop)
        agent.tool_context = SimpleNamespace(
            organization=SimpleNamespace(id="org-1"),
            workspace=SimpleNamespace(id="ws-1", name="Default"),
            user=SimpleNamespace(id="user-1", email="user@example.com"),
            background_analysis=None,
            require_foreground_execution=lambda: None,
        )
        agent.conversation = conversation
        agent.workspace_check = None
        agent.usage_check = None
        agent.workspace_ended = False
        agent._budget_paused = False
        agent.model_used = ""
        agent.llm_client = SimpleNamespace(
            stream_with_retry=_fake_stream,
            _simple_input_tokens=0,
            _simple_output_tokens=0,
        )
        agent.prompt_builder = MagicMock()
        agent.context_manager = SimpleNamespace(
            compact_if_needed=AsyncMock(return_value=(conversation, [])),
            prepare_messages=lambda sys_p, hist, msg, **_kw: [
                {"role": "system", "content": sys_p},
                {"role": "user", "content": msg},
            ],
            truncate_messages=lambda msgs: msgs,
            truncate_result=lambda text, max_chars=None: text,
            MAX_EXACT_RESULT_CHARS=100_000,
            estimate_messages_tokens=lambda _msgs: 10,
            estimate_tools_tokens=lambda _tools: 10,
            MAX_PROMPT_TOKENS=100_000,
        )
        agent.tools = []
        agent._all_tools = []
        agent.mode = "general"
        agent.total_input_tokens = 0
        agent.total_output_tokens = 0
        agent._cached_openai_tools = None
        agent._budget_warned = False
        agent.partial_content = ""
        agent.final_turn_content = ""
        agent.partial_tool_calls = []
        agent.assistant_message_id = None
        agent.conversation_deleted = False
        agent._pending_dataset_appends = {}
        agent._confirmed_destructive_calls = set()
        agent._pending_destructive_confirmations = []
        agent._pending_refused_access_changes = []
        agent._pending_updates = None
        agent._conversation_deleted = AsyncMock(return_value=False)
        agent._recheck_workspace_access = AsyncMock(return_value=True)
        agent._workspace_refusal = AsyncMock(return_value=None)
        agent._read_pending_refused_access_changes = MagicMock(return_value=[])
        agent._write_pending_refused_access_changes = AsyncMock()

        def _read_pending():
            return list(
                conversation.metadata.get("pending_destructive_confirmation", [])
            )

        async def _write_pending(items):
            if items:
                conversation.metadata["pending_destructive_confirmation"] = list(items)
            else:
                conversation.metadata.pop("pending_destructive_confirmation", None)

        agent._read_pending_destructive_confirmations = _read_pending
        agent._write_pending_destructive_confirmations = _write_pending

        async def _fake_dispatch_builtin_tool(_tool, _tool_name, args):
            captured_exec_args.append(dict(args))
            return '{"ok": true}', False, None

        agent._dispatch_builtin_tool = _fake_dispatch_builtin_tool
        return agent

    conversation = SimpleNamespace(
        id="conv-confirm-1",
        pk="conv-confirm-1",
        title="Existing",
        context_summary="",
        metadata={},
    )
    sent_events: list[dict] = []

    async def _send_cb(event: dict):
        sent_events.append(event)

    patches = (
        patch(
            "ee.falcon_ai._compat.analysis_transport_scope",
            return_value=nullcontext(),
        ),
        patch("ee.falcon_ai._compat.current_guard", return_value=None),
        patch("ee.falcon_ai._compat.background_tool_denial", return_value=None),
        patch("ee.falcon_ai.agent.summary_has_stored_content", return_value=False),
        patch("ee.falcon_ai.agent.detect_mode", return_value="general"),
        patch(
            "ee.falcon_ai.agent.filter_tools_for_message",
            side_effect=lambda tools, *_a, **_kw: list(tools),
        ),
        patch("ee.falcon_ai.agent.is_access_change_tool", return_value=False),
        patch(
            "ee.falcon_ai.agent.frame_tool_result", side_effect=lambda text, **_kw: text
        ),
    )

    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
    ):
        agent1 = _build_agent(conversation, [_tool_turn(secret_args)])
        res1 = async_to_sync(agent1.run)(
            "rotate credentials",
            [],
            _send_cb,
            system_prompt_override="Test prompt",
            tools_override=[fake_tool],
        )

    assert res1["finish_reason"] == "confirmation_required"
    assert captured_exec_args == []

    # 1. Streamed question + final content must show [Filtered] and omit raw secret.
    token_texts = [
        e["data"]["delta"] for e in sent_events if e.get("type") == "text_delta"
    ]
    assert len(token_texts) == 1
    assert "[Filtered]" in token_texts[0]
    assert "x-secret-db-pass" not in token_texts[0]
    assert "[Filtered]" in res1["content"]
    assert "x-secret-db-pass" not in res1["content"]

    # 2. Persisted pending_destructive_confirmation must store redacted args + SHA-256 digest.
    pending = conversation.metadata["pending_destructive_confirmation"]
    assert len(pending) == 1
    assert pending[0]["args"]["secret_values"]["DB_PASSWORD"] == "[Filtered]"
    assert "args_canonical" not in pending[0]
    assert len(pending[0]["args_digest"]) == 64
    assert "x-secret-db-pass" not in json.dumps(pending)

    # 3. Confirming with the exact raw secret executes the tool via digest match.
    with (
        patch(
            "ee.falcon_ai._compat.analysis_transport_scope",
            return_value=nullcontext(),
        ),
        patch("ee.falcon_ai._compat.current_guard", return_value=None),
        patch("ee.falcon_ai._compat.background_tool_denial", return_value=None),
        patch("ee.falcon_ai.agent.summary_has_stored_content", return_value=False),
        patch("ee.falcon_ai.agent.detect_mode", return_value="general"),
        patch(
            "ee.falcon_ai.agent.filter_tools_for_message",
            side_effect=lambda tools, *_a, **_kw: list(tools),
        ),
        patch("ee.falcon_ai.agent.is_access_change_tool", return_value=False),
        patch(
            "ee.falcon_ai.agent.frame_tool_result", side_effect=lambda text, **_kw: text
        ),
    ):
        agent2 = _build_agent(conversation, [_tool_turn(secret_args), done_turn])
        res2 = async_to_sync(agent2.run)(
            "Yes, confirm.",
            [],
            AsyncMock(),
            system_prompt_override="Test prompt",
            tools_override=[fake_tool],
        )

    assert res2["finish_reason"] != "confirmation_required"
    assert len(captured_exec_args) == 1
    assert captured_exec_args[0]["secret_values"]["DB_PASSWORD"] == "x-secret-db-pass"
    assert "pending_destructive_confirmation" not in conversation.metadata
