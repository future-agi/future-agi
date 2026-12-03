"""Falcon chat fetches links in a message only for a chat it will answer.

The page fetch is replaced by a spy, so nothing leaves the test process.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from asgiref.sync import async_to_sync

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

GUIDE_URL = "https://example.com/guide"
MESSAGE = f"Summarize {GUIDE_URL}"
GUIDE_TEXT = "Synthetic guide text 5d1a"
USAGE_DENIAL = "Synthetic usage limit reached"


@pytest.fixture
def chat_scope(user, workspace):
    """The owner's conversation plus another member of the same workspace."""
    # The user fixture leaves the workspace in context; rows below set their
    # own organization and workspace.
    clear_workspace_context()
    organization = user.organization
    other = User.objects.create_user(
        email=f"falcon-other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="test-password-not-a-secret",
        name="Falcon Other Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=other,
        organization_membership=membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    conversation = Conversation.no_workspace_objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        title="Synthetic conversation",
    )
    return SimpleNamespace(
        owner=user,
        other=other,
        organization=organization,
        workspace=workspace,
        conversation_id=str(conversation.id),
    )


def _stub_agent(calls):
    """Agent stand-in that records the message instead of calling a model."""

    class StubAgent:
        def __init__(self, tool_context, conversation):
            self.partial_content = ""
            self.partial_tool_calls = []
            self.assistant_message_id = None
            self.mode = "general"
            self.total_input_tokens = 0
            self.total_output_tokens = 0
            self.llm_client = SimpleNamespace(_gateway_cost=0)

        async def run(self, *, user_message, **kwargs):
            calls.append(user_message)
            return {
                "id": str(uuid.uuid4()),
                "content": "Done.",
                "tool_calls": [],
                "completion_card": None,
                "model_used": "stub-model",
                "mode": "general",
                "input_tokens": 0,
                "output_tokens": 0,
            }

    return StubAgent


def _page():
    return SimpleNamespace(
        status_code=200,
        headers={"content-type": "text/plain"},
        content=GUIDE_TEXT.encode(),
        raise_for_status=lambda: None,
    )


def _chat(scope, user, *, workspace="default", usage_allowed=True, **extra):
    """Send one chat frame as ``user`` and wait for the run it starts."""
    if workspace == "default":
        workspace = scope.workspace
    consumer = FalconAIConsumer()
    consumer.scope = {"type": "websocket", "query_string": b"", "user": user}
    consumer.user = user
    consumer.organization = scope.organization
    consumer.organization_id = str(scope.organization.id)
    consumer.workspace = workspace
    consumer.workspace_id = str(workspace.id) if workspace else None
    consumer.send_json = AsyncMock()

    frame = {"conversation_id": scope.conversation_id, "message": MESSAGE}
    frame.update(extra)
    calls = []
    safe_fetch = Mock(return_value=_page())
    usage = SimpleNamespace(
        allowed=usage_allowed, reason="" if usage_allowed else USAGE_DENIAL
    )

    async def drive():
        await consumer._handle_chat(frame)
        task = consumer._agent_task
        if task is not None:
            await task

    with (
        patch("ee.falcon_ai.url_fetcher.safe_fetch", safe_fetch),
        patch("ee.falcon_ai.consumers.AgentLoop", _stub_agent(calls)),
        patch("ee.falcon_ai.consumers.StreamBuffer"),
        patch("ee.falcon_ai.consumers.check_usage", return_value=usage),
        patch.object(FalconAIConsumer, "_save_assistant_message", AsyncMock()),
    ):
        async_to_sync(drive)()

    frames = [call.args[0] for call in consumer.send_json.await_args_list]
    return frames, calls, safe_fetch


def _errors(frames):
    return [frame for frame in frames if frame.get("type") == "error"]


def _error_frame(error, conversation_id):
    return {
        "type": "error",
        "data": {"error": error, "conversation_id": conversation_id},
    }


# The socket helpers run their queries through database_sync_to_async, which
# needs real transactions rather than the per-test rollback block.
@pytest.mark.django_db(transaction=True)
class TestChatLinkFetchOrder:
    def test_owner_with_credit_fetches_the_link_once(self, chat_scope):
        frames, calls, safe_fetch = _chat(chat_scope, chat_scope.owner)

        assert _errors(frames) == []
        assert safe_fetch.call_count == 1
        assert safe_fetch.call_args.args == (GUIDE_URL,)
        assert safe_fetch.call_args.kwargs["method"] == "GET"
        assert len(calls) == 1
        assert calls[0].startswith(MESSAGE)
        assert GUIDE_TEXT in calls[0]

    def test_other_user_gets_not_found_and_no_fetch(self, chat_scope):
        frames, calls, safe_fetch = _chat(chat_scope, chat_scope.other)

        assert frames == [
            _error_frame("Conversation not found", chat_scope.conversation_id)
        ]
        safe_fetch.assert_not_called()
        assert calls == []

    def test_owner_over_limit_gets_usage_denial_and_no_fetch(self, chat_scope):
        frames, calls, safe_fetch = _chat(
            chat_scope, chat_scope.owner, usage_allowed=False
        )

        assert frames == [_error_frame(USAGE_DENIAL, chat_scope.conversation_id)]
        safe_fetch.assert_not_called()
        assert calls == []

    def test_chat_without_workspace_is_refused_before_any_fetch(self, chat_scope):
        frames, calls, safe_fetch = _chat(chat_scope, chat_scope.owner, workspace=None)

        assert frames == [
            _error_frame(
                "No workspace is available for this chat",
                chat_scope.conversation_id,
            )
        ]
        safe_fetch.assert_not_called()
        assert calls == []

    def test_unknown_skill_is_refused_before_any_fetch(self, chat_scope):
        frames, calls, safe_fetch = _chat(
            chat_scope, chat_scope.owner, skill_id=str(uuid.uuid4())
        )

        assert frames == [_error_frame("Skill not found", chat_scope.conversation_id)]
        safe_fetch.assert_not_called()
        assert calls == []
