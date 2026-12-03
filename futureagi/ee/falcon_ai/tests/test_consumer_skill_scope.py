"""Falcon chat applies only skills that the socket's workspace can use."""

import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.prompt_builder import PromptBuilder

CUSTOM_MARKER = "Synthetic marker 41c7: reply in exactly three bullet points."
BUILTIN_MARKER = "Synthetic marker 9b2e: start every reply with a short summary."


@dataclass
class _Scope:
    organization: object
    workspace_a: object
    workspace_b: object
    custom_skill: object
    builtin_skill: object


def _organization_with_two_workspaces():
    """One organization, two workspaces, a custom skill in A, a global builtin."""
    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from ee.falcon_ai.models import Skill
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    suffix = uuid.uuid4().hex[:12]
    organization = Organization.objects.create(name=f"Synthetic skills {suffix}")
    set_workspace_context(organization=organization)
    try:
        owner = User.objects.create_user(
            email=f"falcon-skills-{suffix}@example.invalid",
            password="Synthetic-falcon-skills-password",
            name="Synthetic Skill Owner",
            organization=organization,
            organization_role="Member",
        )
    finally:
        clear_workspace_context()
    workspace_a, workspace_b = (
        Workspace.objects.create(
            name=f"Synthetic workspace {label} {suffix}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=owner,
        )
        for label in ("A", "B")
    )
    custom_skill = Skill.no_workspace_objects.create(
        organization=organization,
        workspace=workspace_a,
        name="Synthetic release notes",
        slug=f"synthetic-release-notes-{suffix}",
        description="",
        instructions=CUSTOM_MARKER,
        is_builtin=False,
        created_by=owner,
    )
    builtin_skill = Skill.no_workspace_objects.create(
        organization=None,
        workspace=None,
        name="Synthetic builtin",
        slug=f"synthetic-builtin-{suffix}",
        description="",
        instructions=BUILTIN_MARKER,
        is_builtin=True,
    )
    assert custom_skill.organization_id == organization.id
    assert custom_skill.workspace_id == workspace_a.id
    assert builtin_skill.organization_id is None
    assert builtin_skill.workspace_id is None
    return _Scope(
        organization=organization,
        workspace_a=workspace_a,
        workspace_b=workspace_b,
        custom_skill=custom_skill,
        builtin_skill=builtin_skill,
    )


def _stub_model_agent(calls):
    """Agent stand-in that renders the system prompt instead of calling a model."""

    class StubModelAgent:
        def __init__(self, tool_context, conversation):
            self.tool_context = tool_context
            self.partial_content = ""
            self.partial_tool_calls = []
            self.assistant_message_id = None
            self.mode = "general"
            self.total_input_tokens = 0
            self.total_output_tokens = 0
            self.llm_client = SimpleNamespace(_gateway_cost=0)

        async def run(self, *, user_message, skill=None, **kwargs):
            prompt = PromptBuilder().build(
                mode="general",
                skill=skill,
                memories=[],
                tools=[],
                context="",
                workspace_name=self.tool_context.workspace.name,
                user_email="member@example.invalid",
            )
            calls.append({"prompt": prompt, "user_message": user_message})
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

    return StubModelAgent


def _no_usage(self, *args, **kwargs):
    return None


def _member_of(scope, workspace):
    """A plain organization member whose only workspace is ``workspace``.

    With ``workspace`` None the member belongs to no workspace at all.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    suffix = uuid.uuid4().hex[:12]
    set_workspace_context(organization=scope.organization)
    try:
        member = User.objects.create_user(
            email=f"falcon-member-{suffix}@example.invalid",
            password="Synthetic-falcon-skills-password",
            name="Synthetic Member",
            organization=scope.organization,
            organization_role="Member",
        )
    finally:
        clear_workspace_context()
    membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=scope.organization,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=workspace,
            organization_membership=membership,
            role="Workspace Member",
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    assert member.config == {}
    return member


def _connect(user, query_string):
    """Open a socket for ``user`` through the consumer's own connect path."""
    consumer = FalconAIConsumer()
    consumer.scope = {"type": "websocket", "query_string": query_string, "user": user}
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    with patch("ee.falcon_ai.consumers.check_ee_feature"):
        async_to_sync(consumer.connect)()
    consumer.close.assert_not_awaited()
    consumer.accept.assert_awaited_once()
    return consumer


def _chat(scope, workspace, frame):
    """Send one chat frame on a socket bound to ``workspace``."""
    consumer = FalconAIConsumer()
    consumer.scope = {"type": "websocket", "query_string": b"", "user": None}
    consumer.user = MagicMock(id=uuid.uuid4(), email="member@example.invalid")
    consumer.organization = scope.organization
    consumer.organization_id = str(scope.organization.id)
    consumer.workspace = workspace
    consumer.workspace_id = str(workspace.id)
    return _send(consumer, frame)


def _send(consumer, frame):
    """Send one chat frame on ``consumer`` with a stub model."""
    calls = []
    consumer.send_json = AsyncMock()
    consumer._membership = MagicMock(
        spec=consumer._membership, ensure_member=AsyncMock(return_value=True)
    )

    save_user_message = AsyncMock(return_value=MagicMock(id=uuid.uuid4()))
    history = AsyncMock(return_value=(MagicMock(id=uuid.uuid4()), []))

    async def drive():
        await consumer.receive_json(frame)
        if consumer._agent_task is not None:
            await consumer._agent_task

    with (
        patch("ee.falcon_ai.consumers.AgentLoop", _stub_model_agent(calls)),
        patch("ee.falcon_ai.consumers.StreamBuffer"),
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch.object(FalconAIConsumer, "_save_user_message", save_user_message),
        patch.object(FalconAIConsumer, "_get_conversation_and_history", history),
        patch.object(FalconAIConsumer, "_save_assistant_message", AsyncMock()),
        patch.object(FalconAIConsumer, "_emit_chat_usage", _no_usage),
    ):
        async_to_sync(drive)()

    frames = [call.args[0] for call in consumer.send_json.await_args_list]
    return frames, calls, save_user_message


def _frame(skill, selection, conversation_id):
    if selection == "id":
        return {
            "type": "chat",
            "conversation_id": conversation_id,
            "message": "Draft the summary",
            "skill_id": str(skill.id),
        }
    return {
        "type": "chat",
        "conversation_id": conversation_id,
        "message": f"/{skill.slug} Draft the summary",
    }


def _errors(frames):
    return [frame for frame in frames if frame.get("type") == "error"]


def _error_frame(error, conversation_id):
    return {
        "type": "error",
        "data": {"error": error, "conversation_id": conversation_id},
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selection", ["id", "slash"])
def test_custom_skill_applies_in_its_own_workspace(selection):
    scope = _organization_with_two_workspaces()
    conversation_id = str(uuid.uuid4())

    frames, calls, save_user_message = _chat(
        scope,
        scope.workspace_a,
        _frame(scope.custom_skill, selection, conversation_id),
    )

    assert _errors(frames) == []
    assert save_user_message.await_count == 1
    assert len(calls) == 1
    assert CUSTOM_MARKER in calls[0]["prompt"]
    assert calls[0]["user_message"] == "Draft the summary"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selection", ["id", "slash"])
def test_custom_skill_from_other_workspace_is_not_found(selection):
    scope = _organization_with_two_workspaces()
    conversation_id = str(uuid.uuid4())

    frames, calls, save_user_message = _chat(
        scope,
        scope.workspace_b,
        _frame(scope.custom_skill, selection, conversation_id),
    )

    assert frames == [_error_frame("Skill not found", conversation_id)]
    assert calls == []
    assert save_user_message.await_count == 0


def _default_workspace_a(scope):
    from accounts.models.workspace import Workspace

    Workspace.no_workspace_objects.filter(pk=scope.workspace_a.pk).update(
        is_default=True
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selection", ["id", "slash"])
@pytest.mark.parametrize("ask_for_a", [True, False], ids=["ask_a", "no_param"])
def test_member_of_other_workspace_connects_there_and_skill_is_not_found(
    selection, ask_for_a
):
    scope = _organization_with_two_workspaces()
    _default_workspace_a(scope)
    member = _member_of(scope, scope.workspace_b)
    query_string = b""
    if ask_for_a:
        query_string = f"workspace_id={scope.workspace_a.id}".encode()
    conversation_id = str(uuid.uuid4())

    consumer = _connect(member, query_string)
    assert consumer.workspace is not None
    assert consumer.workspace.pk == scope.workspace_b.pk

    frames, calls, save_user_message = _send(
        consumer, _frame(scope.custom_skill, selection, conversation_id)
    )

    assert frames == [_error_frame("Skill not found", conversation_id)]
    assert calls == []
    assert save_user_message.await_count == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selection", ["id", "slash"])
def test_member_of_skill_workspace_connects_there_and_skill_applies(selection):
    scope = _organization_with_two_workspaces()
    _default_workspace_a(scope)
    member = _member_of(scope, scope.workspace_a)
    query_string = f"workspace_id={scope.workspace_a.id}".encode()
    conversation_id = str(uuid.uuid4())

    consumer = _connect(member, query_string)
    assert consumer.workspace.pk == scope.workspace_a.pk

    frames, calls, _ = _send(
        consumer, _frame(scope.custom_skill, selection, conversation_id)
    )

    assert _errors(frames) == []
    assert len(calls) == 1
    assert CUSTOM_MARKER in calls[0]["prompt"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selection", ["id", "slash"])
@pytest.mark.parametrize(
    ("skill_kind", "error"),
    [
        ("custom", "Skill not found"),
        ("builtin", "No workspace is available for this chat"),
    ],
)
def test_member_without_workspace_chat_is_refused(selection, skill_kind, error):
    scope = _organization_with_two_workspaces()
    _default_workspace_a(scope)
    member = _member_of(scope, None)
    query_string = f"workspace_id={scope.workspace_a.id}".encode()
    conversation_id = str(uuid.uuid4())

    consumer = _connect(member, query_string)
    assert consumer.workspace is None

    skill = getattr(scope, f"{skill_kind}_skill")
    frames, calls, _ = _send(consumer, _frame(skill, selection, conversation_id))

    assert frames == [_error_frame(error, conversation_id)]
    assert calls == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selection", ["id", "slash"])
@pytest.mark.parametrize("workspace_label", ["a", "b"])
def test_builtin_skill_applies_in_every_workspace(selection, workspace_label):
    scope = _organization_with_two_workspaces()
    workspace = getattr(scope, f"workspace_{workspace_label}")
    conversation_id = str(uuid.uuid4())

    frames, calls, _ = _chat(
        scope,
        workspace,
        _frame(scope.builtin_skill, selection, conversation_id),
    )

    assert _errors(frames) == []
    assert len(calls) == 1
    assert BUILTIN_MARKER in calls[0]["prompt"]
    assert CUSTOM_MARKER not in calls[0]["prompt"]


@pytest.mark.django_db(transaction=True)
def test_malformed_skill_id_is_not_found():
    scope = _organization_with_two_workspaces()
    conversation_id = str(uuid.uuid4())

    frames, calls, save_user_message = _chat(
        scope,
        scope.workspace_a,
        {
            "type": "chat",
            "conversation_id": conversation_id,
            "message": "Draft the summary",
            "skill_id": "not-a-skill-id",
        },
    )

    assert _errors(frames) == [_error_frame("Skill not found", conversation_id)]
    assert calls == []
    assert save_user_message.await_count == 0


@pytest.mark.django_db(transaction=True)
def test_message_starting_with_a_path_stays_a_plain_chat():
    scope = _organization_with_two_workspaces()
    conversation_id = str(uuid.uuid4())

    frames, calls, save_user_message = _chat(
        scope,
        scope.workspace_a,
        {
            "type": "chat",
            "conversation_id": conversation_id,
            "message": "/api/v1/users returns an empty list",
        },
    )

    assert _errors(frames) == []
    assert save_user_message.await_count == 1
    assert len(calls) == 1
    assert calls[0]["user_message"] == "/api/v1/users returns an empty list"
