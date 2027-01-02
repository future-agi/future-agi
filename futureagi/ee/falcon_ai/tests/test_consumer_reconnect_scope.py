"""Reconnect replay on FalconAIConsumer stays within the conversation's workspace.

Covers the owner reconnecting from a different workspace in the same
organization and reconnect requests carrying a malformed conversation id.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import async_to_sync

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db(transaction=True)

REPLAY_TEXT_MARKER = "synthetic-reconnect-text"
REPLAY_TOOL_MARKER = "synthetic-reconnect-tool-result"


@pytest.fixture
def stream_buffers(monkeypatch):
    """In-memory stand-in for StreamBuffer keyed by conversation id."""
    streams = {}
    reads = []

    class FakeStreamBuffer:
        def __init__(self, conversation_id):
            self.conversation_id = str(conversation_id)

        def get_status(self):
            reads.append(self.conversation_id)
            return streams.get(self.conversation_id, {}).get("status")

        def turn_id(self):
            return None

        def get_all_events(self):
            reads.append(self.conversation_id)
            return list(streams.get(self.conversation_id, {}).get("events", []))

    monkeypatch.setattr("ee.falcon_ai.consumers.StreamBuffer", FakeStreamBuffer)
    return streams, reads


def _seed_stream(streams, conversation_id, status):
    """Buffer a text delta and a tool result for the conversation."""
    cid = str(conversation_id)
    events = [
        {
            "type": "text_delta",
            "data": {"delta": REPLAY_TEXT_MARKER, "conversation_id": cid},
        },
        {
            "type": "tool_call_result",
            "data": {
                "call_id": "synthetic-call",
                "tool_name": "synthetic_tool",
                "status": "completed",
                "result_summary": REPLAY_TOOL_MARKER,
                "conversation_id": cid,
            },
        },
    ]
    if status == "done":
        events.append(
            {
                "type": "done",
                "data": {"message_id": str(uuid.uuid4()), "conversation_id": cid},
            }
        )
    streams[cid] = {"status": status, "events": events}
    return events


def _make_consumer(user):
    consumer = FalconAIConsumer()
    consumer.scope = {
        "type": "websocket",
        "query_string": b"",
        "user": user,
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    consumer._membership = MagicMock(
        spec=consumer._membership,
        ensure_member=AsyncMock(return_value=True),
        closed=False,
    )
    return consumer


def _reconnect_frames(user, organization, workspace, conversation_id):
    """Send a reconnect frame as ``user`` in ``workspace`` and return replies."""
    consumer = _make_consumer(user)
    consumer.user = user
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = workspace
    consumer._workspace_still_allowed = AsyncMock(return_value=True)
    async_to_sync(consumer.receive_json)(
        {"type": "reconnect", "conversation_id": str(conversation_id)}
    )
    return [call.args[0] for call in consumer.send_json.call_args_list]


def _second_workspace_for_owner(user, organization):
    other_workspace = Workspace.objects.create(
        name="Second Reconnect Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    org_membership = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).first()
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=other_workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    return other_workspace


@pytest.mark.parametrize("status", ["running", "done"])
def test_owner_reconnecting_from_another_workspace_does_not_replay_stream(
    stream_buffers, conversation, user, workspace, status
):
    streams, reads = stream_buffers
    events = _seed_stream(streams, conversation.id, status)
    organization = user.organization

    own_workspace_frames = _reconnect_frames(
        user, organization, workspace, conversation.id
    )
    assert own_workspace_frames[0] == {
        "type": "reconnect_status",
        "data": {
            "status": status,
            "event_count": len(events),
            "conversation_id": str(conversation.id),
        },
    }
    assert own_workspace_frames[1:] == events
    assert REPLAY_TEXT_MARKER in str(own_workspace_frames)
    assert REPLAY_TOOL_MARKER in str(own_workspace_frames)

    other_workspace = _second_workspace_for_owner(user, organization)
    reads.clear()

    other_workspace_frames = _reconnect_frames(
        user, organization, other_workspace, conversation.id
    )
    assert other_workspace_frames == [
        {
            "type": "error",
            "data": {
                "error": "Conversation not found",
                "conversation_id": str(conversation.id),
            },
        }
    ]
    assert REPLAY_TEXT_MARKER not in str(other_workspace_frames)
    assert REPLAY_TOOL_MARKER not in str(other_workspace_frames)
    assert reads == []


@pytest.mark.parametrize(
    "malformed_id",
    [
        "not-a-uuid",
        "12345",
        "00000000-0000-0000-0000-00000000000z",
    ],
)
def test_reconnect_with_malformed_conversation_id_returns_not_found(
    stream_buffers, user, workspace, malformed_id
):
    streams, reads = stream_buffers
    _seed_stream(streams, malformed_id, "running")

    frames = _reconnect_frames(user, user.organization, workspace, malformed_id)

    assert frames == [
        {
            "type": "error",
            "data": {
                "error": "Conversation not found",
                "conversation_id": malformed_id,
            },
        }
    ]
    assert REPLAY_TEXT_MARKER not in str(frames)
    assert REPLAY_TOOL_MARKER not in str(frames)
    assert reads == []


@pytest.mark.parametrize("status", ["running", "done"])
def test_owner_reconnecting_from_default_workspace_cannot_replay_private_conversation(
    stream_buffers, user, workspace, status
):
    streams, reads = stream_buffers
    organization = user.organization
    assert workspace.is_default is True

    private_workspace = _second_workspace_for_owner(user, organization)
    private_conversation = Conversation.objects.create(
        user=user,
        organization=organization,
        workspace=private_workspace,
        title="Private Workspace Conversation",
    )
    events = _seed_stream(streams, private_conversation.id, status)

    own_workspace_frames = _reconnect_frames(
        user, organization, private_workspace, private_conversation.id
    )
    assert own_workspace_frames[0] == {
        "type": "reconnect_status",
        "data": {
            "status": status,
            "event_count": len(events),
            "conversation_id": str(private_conversation.id),
        },
    }
    assert own_workspace_frames[1:] == events
    assert REPLAY_TEXT_MARKER in str(own_workspace_frames)
    assert REPLAY_TOOL_MARKER in str(own_workspace_frames)

    reads.clear()

    default_workspace_frames = _reconnect_frames(
        user, organization, workspace, private_conversation.id
    )
    assert default_workspace_frames == [
        {
            "type": "error",
            "data": {
                "error": "Conversation not found",
                "conversation_id": str(private_conversation.id),
            },
        }
    ]
    assert REPLAY_TEXT_MARKER not in str(default_workspace_frames)
    assert REPLAY_TOOL_MARKER not in str(default_workspace_frames)
    assert reads == []
