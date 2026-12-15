"""Streamed Falcon tool calls with malformed or non-object JSON arguments are
rejected with a validation error before dispatch instead of coercing to ``{}``."""

import json
import uuid
from unittest.mock import AsyncMock, Mock, patch

import pytest
from asgiref.sync import sync_to_async

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.registry import registry as tool_registry
from ee.falcon_ai.agent import SELF_CORRECTION_THRESHOLD, AgentLoop
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation, Message
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db(transaction=True)


def _stream_tool_fragments(call_id: str, name: str, fragments: list[str], *, index=0):
    """Yield streamed OpenAI-format delta chunks for a single tool call."""
    yield {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": call_id,
                            "function": {"name": name, "arguments": fragments[0]},
                        }
                    ]
                },
                "finish_reason": None,
            }
        ],
        "model": "test-model",
    }
    for fragment in fragments[1:]:
        yield {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": index, "function": {"arguments": fragment}}
                        ]
                    },
                    "finish_reason": None,
                }
            ],
            "model": "test-model",
        }
    yield {
        "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
        "model": "test-model",
    }


def _count_org_keys(organization) -> int:
    return OrgApiKey.no_workspace_objects.filter(organization=organization).count()


def _create_member(organization, workspace):
    suffix = uuid.uuid4().hex[:8]
    member = User.objects.create_user(
        email=f"falcon-member-{suffix}@example.invalid",
        password="Synthetic-falcon-member-password",
        name="Synthetic Falcon Member",
        organization=organization,
        organization_role="Member",
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role="Workspace Member",
        level=Level.MEMBER,
        is_active=True,
        organization_membership=org_membership,
    )
    return User.objects.get(pk=member.pk)


class TestMalformedCreateApiKeyArguments:
    @pytest.mark.asyncio
    async def test_truncated_create_api_key_rejected_then_complete_mcp_key_created(
        self, falcon_context, conversation, auth_client, monkeypatch
    ):
        tool = tool_registry.get("create_api_key")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        org = falcon_context.organization
        api_value = f"synthetic-api-{uuid.uuid4().hex}"
        secret_value = f"synthetic-secret-{uuid.uuid4().hex}"
        sentinels = (api_value, secret_value)

        def values_in(text: str) -> list[str]:
            return [value for value in sentinels if value in text]

        requests: list[list[dict]] = []
        turn_snapshots: list[dict] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            turn = len(requests)
            if turn == 1:
                for chunk in _stream_tool_fragments(
                    "call_truncated",
                    "create_api_key",
                    ['{"key_type":', '"mcp"'],
                ):
                    yield chunk
                return
            if turn == 2:
                key_count = await sync_to_async(_count_org_keys)(org)
                turn_snapshots.append(
                    {
                        "key_count": key_count,
                        "spy_calls": spy.call_count,
                        "one_time_calls": one_time_callback.call_count,
                    }
                )
                for chunk in _stream_tool_fragments(
                    "call_complete",
                    "create_api_key",
                    ['{"key_type":', '"mcp"}'],
                ):
                    yield chunk
                return
            yield {
                "choices": [
                    {
                        "delta": {"content": "Created your MCP API key."},
                        "finish_reason": "stop",
                    }
                ],
                "model": "test-model",
            }

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = stream
        send_callback = AsyncMock()
        one_time_callback = AsyncMock()

        with (
            patch.object(OrgApiKey, "generate_api_key", return_value=api_value),
            patch.object(OrgApiKey, "generate_secret_key", return_value=secret_value),
        ):
            result = await agent.run(
                "Create an MCP API key",
                [],
                send_callback,
                context_page="general",
                one_time_callback=one_time_callback,
            )

        # Before Turn 2 ran, Turn 1's truncated JSON must not have dispatched
        # create_api_key or created any OrgApiKey.
        assert turn_snapshots == [{"key_count": 0, "spy_calls": 0, "one_time_calls": 0}]
        assert spy.call_count == 1
        assert len(requests) == 3

        # Turn 2 saw the syntactic validation error for call_truncated.
        turn2_tool_msgs = [
            m
            for m in requests[1]
            if m.get("role") == "tool" and m.get("tool_call_id") == "call_truncated"
        ]
        assert len(turn2_tool_msgs) == 1
        assert "Invalid JSON in tool arguments" in turn2_tool_msgs[0]["content"]

        # Exactly one MCP key exists (and zero unintended 'user' keys).
        saved_keys = await sync_to_async(
            lambda: list(
                OrgApiKey.no_workspace_objects.filter(organization=org).values(
                    "id", "name", "type", "enabled", "api_key", "secret_key"
                )
            )
        )()
        assert len(saved_keys) == 1
        assert saved_keys[0]["type"] == "mcp"
        assert saved_keys[0]["name"] == "mcp_key"
        assert saved_keys[0]["enabled"] is True
        assert saved_keys[0]["api_key"] == api_value
        assert saved_keys[0]["secret_key"] == secret_value

        # Tool call log shows the rejected malformed call first, then the valid
        # MCP call; tool_call_start was emitted only for the valid call.
        assert [(c["tool_name"], c["status"]) for c in result["tool_calls"]] == [
            ("create_api_key", "error"),
            ("create_api_key", "completed"),
        ]
        assert (
            "Invalid JSON in tool arguments" in result["tool_calls"][0]["result_full"]
        )
        events = [c.args[0] for c in send_callback.call_args_list]
        start_events = [e for e in events if e["type"] == "tool_call_start"]
        assert len(start_events) == 1
        assert start_events[0]["data"]["params"] == {"key_type": "mcp"}

        # Sensitive credential surface: one_time_callback delivers the full pair
        # once (for the valid MCP key only), while events, history, and HTTP
        # conversation reload carry only key ID and masked prefix.
        [shown] = [c.args[0] for c in one_time_callback.call_args_list]
        assert shown["type"] == "tool_call_result"
        assert shown["data"]["call_id"] == result["tool_calls"][1]["call_id"]
        assert values_in(shown["data"]["result_full"]) == list(sentinels)
        assert values_in(json.dumps(events, default=str)) == []
        assert values_in(json.dumps(result, default=str)) == []
        assert values_in(json.dumps(requests[2], default=str)) == []
        assert str(saved_keys[0]["id"]) in result["tool_calls"][1]["result_full"]
        assert f"{api_value[:8]}..." in result["tool_calls"][1]["result_full"]

        consumer = FalconAIConsumer()
        consumer.user = falcon_context.user
        consumer.organization = org
        consumer.organization_id = str(org.pk)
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

        reloaded = await sync_to_async(auth_client.get)(
            f"/falcon-ai/conversations/{conversation.id}/"
        )
        assert reloaded.status_code == 200
        assert values_in(reloaded.content.decode()) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw_arguments",
        [
            '{"key_type":"mcp"',
            '{"name":',
            "null",
            "[]",
            "false",
            "0",
            '""',
            '"mcp"',
            "123",
            "   ",
        ],
    )
    async def test_malformed_and_non_object_arguments_never_dispatch_tool(
        self, falcon_context, conversation, monkeypatch, raw_arguments
    ):
        tool = tool_registry.get("create_api_key")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        requests: list[list[dict]] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            if len(requests) == 1:
                for chunk in _stream_tool_fragments(
                    "call_bad", "create_api_key", [raw_arguments]
                ):
                    yield chunk
                return
            yield {
                "choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}],
                "model": "test-model",
            }

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = stream
        send_callback = AsyncMock()
        one_time_callback = AsyncMock()

        result = await agent.run(
            "Create an API key",
            [],
            send_callback,
            context_page="general",
            one_time_callback=one_time_callback,
        )

        spy.assert_not_called()
        one_time_callback.assert_not_awaited()
        assert await sync_to_async(_count_org_keys)(falcon_context.organization) == 0
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("create_api_key", "error")
        assert "Invalid" in call["result_full"]
        events = [c.args[0] for c in send_callback.call_args_list]
        assert not [e for e in events if e["type"] == "tool_call_start"]
        tool_msgs = [
            m
            for m in requests[1]
            if m.get("role") == "tool" and m.get("tool_call_id") == "call_bad"
        ]
        assert len(tool_msgs) == 1
        assert "Invalid" in tool_msgs[0]["content"]

    @pytest.mark.asyncio
    async def test_non_admin_syntactic_validation_runs_before_permission_check(
        self, user, workspace, monkeypatch
    ):
        org = user.organization
        member = await sync_to_async(_create_member)(org, workspace)
        member_context = ToolContext(
            user=member, organization=org, workspace=workspace, support_session=False
        )
        member_conversation = await sync_to_async(
            Conversation.no_workspace_objects.create
        )(
            user=member,
            organization=org,
            workspace=workspace,
            title="Member Conversation",
        )

        tool = tool_registry.get("create_api_key")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        requests: list[list[dict]] = []
        spy_count_after_turn1: list[int] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            turn = len(requests)
            if turn == 1:
                for chunk in _stream_tool_fragments(
                    "call_bad_member", "create_api_key", ['{"key_type":"mcp"']
                ):
                    yield chunk
                return
            if turn == 2:
                spy_count_after_turn1.append(spy.call_count)
                for chunk in _stream_tool_fragments(
                    "call_valid_member", "create_api_key", ['{"key_type":"mcp"}']
                ):
                    yield chunk
                return
            yield {
                "choices": [
                    {"delta": {"content": "Not permitted."}, "finish_reason": "stop"}
                ],
                "model": "test-model",
            }

        agent = AgentLoop(member_context, member_conversation)
        agent.llm_client.stream_completion = stream

        result = await agent.run(
            "Create an MCP API key", [], AsyncMock(), context_page="general"
        )

        # Turn 1 stopped at syntactic JSON validation before create_api_key ran;
        # Turn 2 reached create_api_key and failed the existing admin role check.
        assert spy_count_after_turn1 == [0]
        assert spy.call_count == 1
        assert [(c["tool_name"], c["status"]) for c in result["tool_calls"]] == [
            ("create_api_key", "error"),
            ("create_api_key", "error"),
        ]
        assert (
            "Invalid JSON in tool arguments" in result["tool_calls"][0]["result_full"]
        )
        assert "permission" not in result["tool_calls"][0]["result_full"].lower()
        assert (
            "Only Owner or Admin roles can create API keys"
            in result["tool_calls"][1]["result_full"]
        )
        assert await sync_to_async(_count_org_keys)(org) == 0

    @pytest.mark.asyncio
    async def test_mixed_batch_rejects_malformed_call_and_runs_valid_sibling(
        self, falcon_context, conversation, monkeypatch
    ):
        key_tool = tool_registry.get("create_api_key")
        assert key_tool is not None
        spy = Mock(wraps=key_tool.run)
        monkeypatch.setattr(key_tool, "run", spy)

        requests: list[list[dict]] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            if len(requests) == 1:
                yield {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_bad",
                                        "function": {
                                            "name": "create_api_key",
                                            "arguments": '{"key_type":"mcp"',
                                        },
                                    },
                                    {
                                        "index": 1,
                                        "id": "call_whoami",
                                        "function": {
                                            "name": "whoami",
                                            "arguments": "",
                                        },
                                    },
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "model": "test-model",
                }
                return
            yield {
                "choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}],
                "model": "test-model",
            }

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = stream
        send_callback = AsyncMock()

        result = await agent.run("Who am I and create key", [], send_callback)

        spy.assert_not_called()
        assert await sync_to_async(_count_org_keys)(falcon_context.organization) == 0
        assert [(c["tool_name"], c["status"]) for c in result["tool_calls"]] == [
            ("create_api_key", "error"),
            ("whoami", "completed"),
        ]
        assert falcon_context.user.email in result["tool_calls"][1]["result_full"]
        events = [c.args[0] for c in send_callback.call_args_list]
        started_tools = [
            e["data"]["tool_name"] for e in events if e["type"] == "tool_call_start"
        ]
        assert started_tools == ["whoami"]
        turn2_ids = {m["tool_call_id"] for m in requests[1] if m.get("role") == "tool"}
        assert turn2_ids == {"call_bad", "call_whoami"}

    @pytest.mark.asyncio
    async def test_repeated_malformed_calls_trigger_self_correction_hint(
        self, falcon_context, conversation, monkeypatch
    ):
        tool = tool_registry.get("create_api_key")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        requests: list[list[dict]] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            turn = len(requests)
            if turn <= SELF_CORRECTION_THRESHOLD:
                for chunk in _stream_tool_fragments(
                    f"call_bad_{turn}", "create_api_key", ['{"key_type":"mcp"']
                ):
                    yield chunk
                return
            yield {
                "choices": [
                    {
                        "delta": {"content": "Could not format JSON."},
                        "finish_reason": "stop",
                    }
                ],
                "model": "test-model",
            }

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = stream

        result = await agent.run("Create key", [], AsyncMock(), context_page="general")

        spy.assert_not_called()
        assert len(requests) == SELF_CORRECTION_THRESHOLD + 1
        assert len(result["tool_calls"]) == SELF_CORRECTION_THRESHOLD
        assert all(c["status"] == "error" for c in result["tool_calls"])
        system_msgs = [m["content"] for m in requests[-1] if m.get("role") == "system"]
        assert any("consecutive tool call failures" in msg for msg in system_msgs)
