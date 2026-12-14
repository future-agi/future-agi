"""Streamed Falcon tool calls with malformed or non-object JSON arguments are
rejected with a validation error before dispatch instead of coercing to ``{}``."""

import uuid
from unittest.mock import AsyncMock, Mock

import pytest
from asgiref.sync import sync_to_async

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.registry import registry as tool_registry
from ee.falcon_ai.agent import SELF_CORRECTION_THRESHOLD, AgentLoop
from ee.falcon_ai.models import Conversation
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


def _count_workspaces(organization) -> int:
    return Workspace.no_workspace_objects.filter(organization=organization).count()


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


class TestMalformedToolArguments:
    @pytest.mark.asyncio
    async def test_truncated_call_is_rejected_then_the_complete_call_runs(
        self, falcon_context, conversation, monkeypatch
    ):
        tool = tool_registry.get("create_workspace")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        org = falcon_context.organization
        count_before = await sync_to_async(_count_workspaces)(org)
        requests: list[list[dict]] = []
        turn_snapshots: list[dict] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            turn = len(requests)
            if turn == 1:
                for chunk in _stream_tool_fragments(
                    "call_truncated",
                    "create_workspace",
                    ['{"name":', '"qa-space"'],
                ):
                    yield chunk
                return
            if turn == 2:
                count = await sync_to_async(_count_workspaces)(org)
                turn_snapshots.append(
                    {"created": count - count_before, "spy_calls": spy.call_count}
                )
                for chunk in _stream_tool_fragments(
                    "call_complete",
                    "create_workspace",
                    ['{"name":', '"qa-space"}'],
                ):
                    yield chunk
                return
            yield {
                "choices": [
                    {
                        "delta": {"content": "Created your workspace."},
                        "finish_reason": "stop",
                    }
                ],
                "model": "test-model",
            }

        agent = AgentLoop(falcon_context, conversation)
        agent.llm_client.stream_completion = stream
        send_callback = AsyncMock()

        result = await agent.run(
            "Create a workspace named qa-space",
            [],
            send_callback,
            context_page="general",
        )

        # Before Turn 2 ran, Turn 1's truncated JSON must not have dispatched
        # create_workspace or created a workspace.
        assert turn_snapshots == [{"created": 0, "spy_calls": 0}]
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

        # Exactly one workspace was created, with the name from the complete call.
        assert await sync_to_async(_count_workspaces)(org) == count_before + 1
        assert await sync_to_async(
            Workspace.no_workspace_objects.filter(
                organization=org, name="qa-space"
            ).exists
        )()

        # Tool call log shows the rejected malformed call first, then the valid
        # one; tool_call_start was emitted only for the valid call.
        assert [(c["tool_name"], c["status"]) for c in result["tool_calls"]] == [
            ("create_workspace", "error"),
            ("create_workspace", "completed"),
        ]
        assert (
            "Invalid JSON in tool arguments" in result["tool_calls"][0]["result_full"]
        )
        events = [c.args[0] for c in send_callback.call_args_list]
        start_events = [e for e in events if e["type"] == "tool_call_start"]
        assert len(start_events) == 1
        assert start_events[0]["data"]["params"] == {"name": "qa-space"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw_arguments",
        [
            '{"name":"qa-space"',
            '{"name":',
            "null",
            "[]",
            "false",
            "0",
            '""',
            '"qa-space"',
            "123",
            "   ",
        ],
    )
    async def test_malformed_and_non_object_arguments_never_dispatch_tool(
        self, falcon_context, conversation, monkeypatch, raw_arguments
    ):
        tool = tool_registry.get("create_workspace")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        org = falcon_context.organization
        count_before = await sync_to_async(_count_workspaces)(org)
        requests: list[list[dict]] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            if len(requests) == 1:
                for chunk in _stream_tool_fragments(
                    "call_bad", "create_workspace", [raw_arguments]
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

        result = await agent.run(
            "Create a workspace",
            [],
            send_callback,
            context_page="general",
        )

        spy.assert_not_called()
        assert await sync_to_async(_count_workspaces)(org) == count_before
        [call] = result["tool_calls"]
        assert (call["tool_name"], call["status"]) == ("create_workspace", "error")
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

        tool = tool_registry.get("create_workspace")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        count_before = await sync_to_async(_count_workspaces)(org)
        requests: list[list[dict]] = []
        spy_count_after_turn1: list[int] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            turn = len(requests)
            if turn == 1:
                for chunk in _stream_tool_fragments(
                    "call_bad_member", "create_workspace", ['{"name":"qa-space"']
                ):
                    yield chunk
                return
            if turn == 2:
                spy_count_after_turn1.append(spy.call_count)
                for chunk in _stream_tool_fragments(
                    "call_valid_member", "create_workspace", ['{"name":"qa-space"}']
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
            "Create a workspace", [], AsyncMock(), context_page="general"
        )

        # Turn 1 stopped at syntactic JSON validation before create_workspace ran;
        # Turn 2 reached create_workspace and failed the existing admin role check.
        assert spy_count_after_turn1 == [0]
        assert spy.call_count == 1
        assert [(c["tool_name"], c["status"]) for c in result["tool_calls"]] == [
            ("create_workspace", "error"),
            ("create_workspace", "error"),
        ]
        assert (
            "Invalid JSON in tool arguments" in result["tool_calls"][0]["result_full"]
        )
        assert "permission" not in result["tool_calls"][0]["result_full"].lower()
        assert (
            "Only Owner or Admin roles can create workspaces"
            in result["tool_calls"][1]["result_full"]
        )
        assert await sync_to_async(_count_workspaces)(org) == count_before

    @pytest.mark.asyncio
    async def test_mixed_batch_rejects_malformed_call_and_runs_valid_sibling(
        self, falcon_context, conversation, monkeypatch
    ):
        write_tool = tool_registry.get("create_workspace")
        assert write_tool is not None
        spy = Mock(wraps=write_tool.run)
        monkeypatch.setattr(write_tool, "run", spy)

        org = falcon_context.organization
        count_before = await sync_to_async(_count_workspaces)(org)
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
                                            "name": "create_workspace",
                                            "arguments": '{"name":"qa-space"',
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

        result = await agent.run("Who am I and create a workspace", [], send_callback)

        spy.assert_not_called()
        assert await sync_to_async(_count_workspaces)(org) == count_before
        assert [(c["tool_name"], c["status"]) for c in result["tool_calls"]] == [
            ("create_workspace", "error"),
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
        tool = tool_registry.get("create_workspace")
        assert tool is not None
        spy = Mock(wraps=tool.run)
        monkeypatch.setattr(tool, "run", spy)

        requests: list[list[dict]] = []

        async def stream(messages, tools=None):
            requests.append([dict(m) for m in messages])
            turn = len(requests)
            if turn <= SELF_CORRECTION_THRESHOLD:
                for chunk in _stream_tool_fragments(
                    f"call_bad_{turn}", "create_workspace", ['{"name":"qa-space"']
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

        result = await agent.run(
            "Create a workspace", [], AsyncMock(), context_page="general"
        )

        spy.assert_not_called()
        assert len(requests) == SELF_CORRECTION_THRESHOLD + 1
        assert len(result["tool_calls"]) == SELF_CORRECTION_THRESHOLD
        assert all(c["status"] == "error" for c in result["tool_calls"])
        system_msgs = [m["content"] for m in requests[-1] if m.get("role") == "system"]
        assert any("consecutive tool call failures" in msg for msg in system_msgs)
