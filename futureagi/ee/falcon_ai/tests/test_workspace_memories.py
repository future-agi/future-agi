"""Falcon chat works in a workspace the user can access.

The socket's workspace decides which saved memories go into the system
prompt. A member who cannot access the organization's default workspace gets
a workspace they can access, or none, and never that workspace's memories.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from rest_framework.exceptions import ValidationError

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.consumers import WORKSPACE_ACCESS_CLOSE_CODE, FalconAIConsumer
from ee.falcon_ai.models import Conversation, FalconMemory, Message, Skill
from ee.falcon_ai.prompt_builder import PromptBuilder
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db(transaction=True)

DEFAULT_NOTE = "synthetic-default-workspace-note"
PRIVATE_NOTE = "synthetic-private-workspace-note"


def _private_workspace(organization, owner):
    return Workspace.no_workspace_objects.create(
        name=f"Synthetic private {uuid.uuid4().hex[:8]}",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )


def _member(organization, workspaces):
    """Synthetic organization member with access to ``workspaces`` only."""
    suffix = uuid.uuid4().hex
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
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=workspace,
            organization_membership=org_membership,
            role="Workspace Member",
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    return User.objects.get(pk=member.pk)


def _remember(organization, workspace, owner, value):
    FalconMemory.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        key="synthetic_note",
        value=value,
        created_by=owner,
    )


def _resolve_workspace(member, organization, workspace_id=None):
    consumer = FalconAIConsumer()
    consumer.user = member
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace_id = workspace_id
    return async_to_sync(consumer._get_workspace)()


def _connect(member):
    """Run the socket handshake for ``member`` with no workspace in the URL."""
    consumer = FalconAIConsumer()
    consumer.scope = {"type": "websocket", "query_string": b"", "user": member}
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    consumer._membership = MagicMock(spec=consumer._membership, closed=False)
    with patch("ee.falcon_ai.consumers.check_ee_feature"):
        async_to_sync(consumer.connect)()
    return consumer


def _conversation(member, organization, workspace):
    return Conversation.no_workspace_objects.create(
        user=member,
        organization=organization,
        workspace=workspace,
        title="Synthetic conversation",
    )


def _chat(consumer, conversation, message):
    """Send one chat frame. The agent run is a stub: no model, no task."""
    consumer.send_json = AsyncMock()
    consumer._run_agent = MagicMock()
    consumer._start_agent_run = MagicMock()
    async_to_sync(consumer._handle_chat)(
        {
            "type": "chat",
            "conversation_id": str(conversation.id),
            "message": message,
        }
    )


def _load_memories(member, organization, workspace):
    context = ToolContext(user=member, organization=organization, workspace=workspace)
    agent = AgentLoop(context, conversation=None)
    return async_to_sync(agent._load_memories)()


def _system_prompt(member, organization, workspace):
    """The system prompt as AgentLoop.run builds it for this workspace."""
    return PromptBuilder().build(
        mode="general",
        skill=None,
        memories=_load_memories(member, organization, workspace),
        tools=[],
        context="",
        workspace_name=workspace.name if workspace else None,
        user_email=member.email,
    )


def test_member_without_default_access_gets_their_own_workspace(
    user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [private])
    assert member.can_access_workspace(workspace) is False
    assert member.can_access_workspace(private) is True

    assert _resolve_workspace(member, organization) == private


@pytest.mark.parametrize("hint", ["query", "config"])
def test_default_workspace_hint_is_skipped_without_access(
    hint, user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [private])
    default_id = str(workspace.id)
    if hint == "config":
        member.config = {"currentWorkspaceId": default_id}
    query_id = default_id if hint == "query" else None

    assert _resolve_workspace(member, organization, query_id) == private


@pytest.mark.parametrize("with_query", [False, True])
def test_member_without_any_workspace_gets_none(
    with_query, user, organization, workspace
):
    member = _member(organization, [])
    assert member.can_access_workspace(workspace) is False
    workspace_id = str(workspace.id) if with_query else None

    assert _resolve_workspace(member, organization, workspace_id) is None


def test_member_without_any_workspace_cannot_connect(user, organization, workspace):
    member = _member(organization, [])

    consumer = _connect(member)

    # Refused with a code the client does not retry: accepted only so the
    # browser can read the code, and never joined to the user's group.
    consumer.accept.assert_called_once()
    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    assert consumer._refused is True
    consumer.channel_layer.group_add.assert_not_called()


def test_member_of_default_workspace_connects(user, organization, workspace):
    member = _member(organization, [workspace])

    consumer = _connect(member)

    consumer.accept.assert_called_once()
    consumer.close.assert_not_called()
    assert consumer.workspace == workspace


def test_chat_after_workspace_access_ends_closes_socket(user, organization, workspace):
    member = _member(organization, [workspace])
    consumer = _connect(member)
    consumer.accept.assert_called_once()
    consumer.close.assert_not_called()
    conversation = Conversation.no_workspace_objects.create(
        user=member,
        organization=organization,
        workspace=workspace,
        title="Synthetic conversation",
    )
    assert async_to_sync(consumer._workspace_still_allowed)() is True

    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(is_active=False)
    assert async_to_sync(consumer._workspace_still_allowed)() is False

    # The handler is driven directly: _connect mocks the membership guard.
    async_to_sync(consumer._handle_chat)(
        {
            "type": "chat",
            "conversation_id": str(conversation.id),
            "message": "synthetic chat after access ended",
        }
    )

    consumer.close.assert_called_once_with(code=4003)
    assert not consumer._agent_runs
    assert not Message.no_workspace_objects.filter(conversation=conversation).exists()


def test_chat_in_a_conversation_of_a_lost_workspace_is_refused(
    user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [workspace, private])
    earlier = _conversation(member, organization, workspace)
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(is_active=False)

    consumer = _connect(member)
    consumer.accept.assert_called_once()
    consumer.close.assert_not_called()
    assert consumer.workspace == private
    # A spy, so the test fails if only the save's own lookup refuses the frame.
    consumer._save_user_message = AsyncMock(return_value=None)

    _chat(consumer, earlier, "synthetic chat in a lost workspace")

    consumer.send_json.assert_awaited_once_with(
        {
            "type": "error",
            "data": {
                "code": "workspace_unavailable",
                "error": (
                    "The selected workspace is unavailable. "
                    "Select an accessible workspace and retry."
                ),
                "conversation_id": str(earlier.id),
                "client_message_id": None,
            },
        }
    )
    consumer._save_user_message.assert_not_awaited()
    consumer._run_agent.assert_not_called()
    consumer._start_agent_run.assert_not_called()
    consumer.close.assert_called_once_with(code=4003)
    assert not consumer._agent_runs
    assert not Message.no_workspace_objects.filter(conversation=earlier).exists()


def test_chat_in_a_conversation_of_the_socket_workspace_is_saved(
    user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [private])
    current = _conversation(member, organization, private)
    consumer = _connect(member)
    assert consumer.workspace == private

    _chat(consumer, current, "synthetic chat in the current workspace")

    consumer.send_json.assert_not_awaited()
    consumer._start_agent_run.assert_called_once()
    saved = Message.no_workspace_objects.filter(conversation=current)
    assert [(m.role, m.content) for m in saved] == [
        ("user", "synthetic chat in the current workspace")
    ]


def test_conversation_lookups_are_scoped_to_the_socket_workspace(
    user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [workspace, private])
    earlier = _conversation(member, organization, workspace)
    cid = str(earlier.id)
    consumer = FalconAIConsumer()
    consumer.user = member
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = private

    reply = {"id": str(uuid.uuid4()), "content": "synthetic reply"}
    assert async_to_sync(consumer._owns_conversation)(cid) is False
    assert async_to_sync(consumer._save_user_message)(cid, "synthetic") is None
    assert async_to_sync(consumer._get_conversation_and_history)(cid) == (None, [])
    saved = async_to_sync(consumer._save_assistant_message)(cid, reply, "general")
    assert saved is None
    async_to_sync(consumer._update_conversation_mode)(cid, "general")
    async_to_sync(consumer._update_conversation_tokens)(cid, 50)

    earlier.refresh_from_db()
    assert earlier.mode == ""
    assert earlier.total_tokens == 0
    assert not Message.no_workspace_objects.filter(conversation=earlier).exists()

    # The conversation's own workspace finds it; an empty landing does not.
    consumer.workspace = workspace
    assert async_to_sync(consumer._owns_conversation)(cid) is True
    consumer.workspace = None
    assert async_to_sync(consumer._owns_conversation)(cid) is False


def _reply(conversation):
    return Message.no_workspace_objects.create(
        conversation=conversation, role="assistant", content="synthetic reply"
    )


def _feedback(consumer, message, value):
    consumer.send_json = AsyncMock()
    async_to_sync(consumer._handle_feedback)(
        {"type": "feedback", "message_id": str(message.id), "feedback": value}
    )


def test_feedback_is_scoped_to_the_socket_workspace(user, organization, workspace):
    private = _private_workspace(organization, user)
    member = _member(organization, [workspace, private])
    earlier = _reply(_conversation(member, organization, workspace))
    current = _reply(_conversation(member, organization, private))
    consumer = FalconAIConsumer()
    consumer.user = member
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = private

    _feedback(consumer, earlier, "thumbs_down")

    consumer.send_json.assert_awaited_once_with(
        {"type": "error", "data": {"error": "Message not found"}}
    )
    earlier.refresh_from_db()
    assert earlier.feedback == ""

    _feedback(consumer, current, "thumbs_up")

    consumer.send_json.assert_awaited_once_with(
        {"type": "feedback_updated", "message_id": str(current.id)}
    )
    current.refresh_from_db()
    assert current.feedback == "thumbs_up"

    # The message's own workspace finds it; an empty landing refuses feedback.
    consumer.workspace = workspace
    assert (
        async_to_sync(consumer._update_message_feedback)(earlier.id, "thumbs_up")
        is True
    )
    earlier.refresh_from_db()
    assert earlier.feedback == "thumbs_up"

    consumer.workspace = None
    assert (
        async_to_sync(consumer._update_message_feedback)(earlier.id, "thumbs_down")
        is False
    )
    earlier.refresh_from_db()
    assert earlier.feedback == "thumbs_up"


@pytest.mark.parametrize("skill_home", ["current", "other"])
def test_slash_skill_resolves_only_in_the_socket_workspace(
    skill_home, user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [private])
    slug = f"synthetic-skill-{uuid.uuid4().hex[:8]}"
    skill = Skill.no_workspace_objects.create(
        organization=organization,
        workspace=private if skill_home == "current" else workspace,
        name="Synthetic skill",
        slug=slug,
        instructions="synthetic skill instructions",
    )
    current = _conversation(member, organization, private)
    consumer = _connect(member)
    assert consumer.workspace == private

    _chat(consumer, current, f"/{slug} synthetic question")

    consumer._start_agent_run.assert_called_once()
    resolved = consumer._run_agent.call_args.kwargs["skill_id"]
    assert resolved == (str(skill.id) if skill_home == "current" else None)


@pytest.mark.parametrize("skill_home", ["current", "other"])
def test_agent_gets_skill_id_only_from_the_socket_workspace(
    skill_home, user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [private])
    skill = Skill.no_workspace_objects.create(
        organization=organization,
        workspace=private if skill_home == "current" else workspace,
        name="Synthetic skill",
        slug=f"synthetic-skill-{uuid.uuid4().hex[:8]}",
        instructions="synthetic skill instructions",
    )
    current = _conversation(member, organization, private)
    consumer = _connect(member)
    assert consumer.workspace == private
    consumer.send_json = AsyncMock()
    allowed = SimpleNamespace(allowed=True, reason="")

    with (
        patch("ee.falcon_ai.consumers.check_usage", return_value=allowed),
        patch("ee.falcon_ai.consumers.StreamBuffer"),
        patch("ee.falcon_ai.consumers.AgentLoop") as agent_loop,
    ):
        # The turn stops at the model call: no model, no billing.
        run = agent_loop.return_value.run = AsyncMock(side_effect=RuntimeError)
        async_to_sync(consumer._run_agent)(
            str(current.id), "synthetic question", None, skill_id=str(skill.id)
        )

    run.assert_awaited_once()
    expected = skill if skill_home == "current" else None
    assert run.call_args.kwargs["skill"] == expected


def test_agent_ignores_a_skill_deactivated_after_selection(
    user, organization, workspace
):
    private = _private_workspace(organization, user)
    member = _member(organization, [private])
    skill = Skill.no_workspace_objects.create(
        organization=organization,
        workspace=private,
        name="Synthetic skill",
        slug=f"synthetic-skill-{uuid.uuid4().hex[:8]}",
        instructions="synthetic skill instructions",
        is_active=False,
    )
    current = _conversation(member, organization, private)
    consumer = _connect(member)
    consumer.send_json = AsyncMock()
    allowed = SimpleNamespace(allowed=True, reason="")

    with (
        patch("ee.falcon_ai.consumers.check_usage", return_value=allowed),
        patch("ee.falcon_ai.consumers.StreamBuffer"),
        patch("ee.falcon_ai.consumers.AgentLoop") as agent_loop,
    ):
        run = agent_loop.return_value.run = AsyncMock(side_effect=RuntimeError)
        async_to_sync(consumer._run_agent)(
            str(current.id), "synthetic question", None, skill_id=str(skill.id)
        )

    run.assert_awaited_once()
    assert run.call_args.kwargs["skill"] is None


def test_recreated_memory_is_among_the_newest(user, organization, workspace):
    def save(key):
        return FalconMemory.save_value(
            organization=organization,
            workspace=workspace,
            key=key,
            value="synthetic value",
            source="user",
            user=user,
        )

    original, _ = save("synthetic_recreated")
    for index in range(21):
        save(f"synthetic_newer_{index}")
    original.delete()

    replacement, created = save("synthetic_recreated")

    assert created is True
    assert replacement.id != original.id
    keys = [row["key"] for row in _load_memories(user, organization, workspace)]
    assert len(keys) == 20
    assert keys[0] == "synthetic_recreated"


def test_saving_over_a_legacy_row_of_another_organization_is_a_client_error(
    user, organization, workspace
):
    other = Organization.objects.create(
        name=f"Synthetic other organization {uuid.uuid4().hex[:8]}"
    )
    legacy = FalconMemory.all_objects.create(
        organization=other,
        workspace=workspace,
        key="synthetic_legacy",
        value="synthetic legacy value",
    )

    with pytest.raises(ValidationError) as raised:
        FalconMemory.save_value(
            organization=organization,
            workspace=workspace,
            key="synthetic_legacy",
            value="synthetic new value",
            source="user",
            user=user,
        )

    assert raised.value.status_code == 400
    assert "synthetic legacy value" not in str(raised.value.detail)
    legacy.refresh_from_db()
    assert legacy.value == "synthetic legacy value"
    assert FalconMemory.all_objects.filter(key="synthetic_legacy").count() == 1


def test_member_of_default_workspace_gets_it(user, organization, workspace):
    _private_workspace(organization, user)
    member = _member(organization, [workspace])

    assert _resolve_workspace(member, organization) == workspace
    assert _resolve_workspace(user, organization) == workspace


def test_prompt_leaves_out_memories_of_an_inaccessible_default_workspace(
    user, organization, workspace
):
    private = _private_workspace(organization, user)
    _remember(organization, workspace, user, DEFAULT_NOTE)
    _remember(organization, private, user, PRIVATE_NOTE)
    member = _member(organization, [private])

    resolved = _resolve_workspace(member, organization)
    prompt = _system_prompt(member, organization, resolved)

    assert resolved == private
    assert PRIVATE_NOTE in prompt
    assert DEFAULT_NOTE not in prompt


def test_prompt_has_no_memories_without_a_workspace(user, organization, workspace):
    _remember(organization, workspace, user, DEFAULT_NOTE)
    member = _member(organization, [])

    resolved = _resolve_workspace(member, organization)
    prompt = _system_prompt(member, organization, resolved)

    assert resolved is None
    assert DEFAULT_NOTE not in prompt


def test_memories_load_only_for_an_accessible_workspace(user, organization, workspace):
    private = _private_workspace(organization, user)
    _remember(organization, workspace, user, DEFAULT_NOTE)
    member = _member(organization, [private])

    assert _load_memories(member, organization, workspace) == []
    assert _load_memories(member, organization, None) == []
    assert _load_memories(user, organization, workspace) == [
        {"key": "synthetic_note", "value": DEFAULT_NOTE}
    ]


def test_member_of_default_workspace_gets_its_memories(user, organization, workspace):
    _remember(organization, workspace, user, DEFAULT_NOTE)
    member = _member(organization, [workspace])

    resolved = _resolve_workspace(member, organization)
    prompt = _system_prompt(member, organization, resolved)

    assert resolved == workspace
    assert DEFAULT_NOTE in prompt
