"""Saved create_api_key messages are masked when reloaded.

Rows written before the tool stopped returning the full key pair can still
hold it. The conversation API and the context sent to the model must show a
short prefix instead.
"""

import json
import uuid

import pytest

from ee.falcon_ai.context_manager import ContextManager
from ee.falcon_ai.models import Message
from ee.falcon_ai.serializers import MessageSerializer


def _key_pair():
    # Same format as OrgApiKey.generate_api_key / generate_secret_key.
    return uuid.uuid4().hex, uuid.uuid4().hex


def _values_in(text, values):
    """Values whose first nine characters appear in ``text``."""
    return [value for value in values if value[:9] in text]


def _old_key_message(conversation, api_value, secret_value):
    """An assistant row in the format saved before the masking change."""
    old_display = (
        "## API Key Created\n\n"
        f"**Key ID:** `{uuid.uuid4()}`\n"
        "**Name:** qa-key\n"
        "**Type:** user\n"
        f"**API Key:** `{api_value}`\n"
        f"**Secret Key:** `{secret_value}`\n"
        "**IMPORTANT:** Save these credentials now."
    )
    return Message.objects.create(
        conversation=conversation,
        role="assistant",
        content=(
            f"Your key is ready. API key `{api_value}`, "
            f"secret key `{secret_value}`."
        ),
        tool_calls=[
            {
                "call_id": "call_old_text",
                "tool_name": "create_api_key",
                "tool_description": "Create a new API key",
                "params": {"name": "qa-key", "key_type": "user"},
                "status": "completed",
                "result_summary": "## API Key Created",
                "result_full": old_display,
                # The secret starts before the 200-char cut the model context
                # applies, so a partial value would also show up.
                "result": "." * 185 + secret_value + f" **API Key:** `{api_value}`",
                "step": 1,
            },
            {
                "call_id": "call_old_data",
                "tool_name": "create_api_key",
                "tool_description": "Create a new API key",
                "params": {"name": "qa-key-2", "key_type": "user"},
                "status": "completed",
                "result_summary": "## API Key Created",
                "result_full": old_display,
                "result": {
                    "key_id": str(uuid.uuid4()),
                    "api_key": api_value,
                    "secret_key": secret_value,
                },
                "step": 1,
            },
        ],
    )


def _new_key_message(conversation):
    """An assistant row in the format the tool writes now."""
    key_prefix = f"{uuid.uuid4().hex[:8]}..."
    display = (
        "## API Key Created\n\n"
        f"**Key ID:** `{uuid.uuid4()}`\n"
        "**Name:** qa-key\n"
        "**Type:** user\n"
        f"**Key Prefix:** `{key_prefix}`\n"
        "**Workspace:** Default\n"
        "**Created By:** Test User (test@example.com)\n"
        "**Note:** The full API key and secret key were shown to the user once "
        "in the tool result. They are not available here and cannot be shown "
        "again."
    )
    return Message.objects.create(
        conversation=conversation,
        role="assistant",
        content="Your key is ready.",
        tool_calls=[
            {
                "call_id": "call_new",
                "tool_name": "create_api_key",
                "tool_description": "Create a new API key",
                "params": {"name": "qa-key", "key_type": "user"},
                "status": "completed",
                "result_summary": "## API Key Created",
                "result_full": display,
                "step": 1,
            }
        ],
    )


def _other_tool_message(conversation, trace_id):
    return Message.objects.create(
        conversation=conversation,
        role="assistant",
        content=f"Trace `{trace_id}` has two spans.",
        tool_calls=[
            {
                "call_id": "call_trace",
                "tool_name": "search_traces",
                "tool_description": "Search traces",
                "params": {"query": "latest"},
                "status": "completed",
                "result_summary": f"Trace {trace_id}",
                "result_full": f"Trace {trace_id}: 2 spans",
                "result": f"Trace {trace_id}: 2 spans",
                "step": 1,
            }
        ],
    )


def _history(conversation):
    # Same query the chat consumer uses to load history for the next turn.
    return list(
        conversation.messages.order_by("created_at").values(
            "role", "content", "tool_calls"
        )[:30]
    )


@pytest.mark.django_db
class TestSavedKeyMessageSerializer:
    def test_old_key_pair_is_masked_in_serialized_message(self, conversation):
        api_value, secret_value = _key_pair()
        row = _old_key_message(conversation, api_value, secret_value)

        data = MessageSerializer(row).data
        text = json.dumps(data, default=str)

        assert _values_in(text, (api_value, secret_value)) == []
        assert f"{api_value[:8]}..." in text
        assert f"{secret_value[:8]}..." in text
        assert [tc["call_id"] for tc in data["tool_calls"]] == [
            "call_old_text",
            "call_old_data",
        ]

    def test_reopened_conversation_does_not_return_old_key_pair(
        self, auth_client, conversation
    ):
        api_value, secret_value = _key_pair()
        row = _old_key_message(conversation, api_value, secret_value)

        response = auth_client.get(f"/falcon-ai/conversations/{conversation.id}/")

        assert response.status_code == 200
        body = response.content.decode()
        assert str(row.id) in body
        assert _values_in(body, (api_value, secret_value)) == []

    def test_new_format_and_other_tool_messages_are_unchanged(self, conversation):
        trace_id = uuid.uuid4().hex
        new_row = _new_key_message(conversation)
        other_row = _other_tool_message(conversation, trace_id)

        new_data = MessageSerializer(new_row).data
        other_data = MessageSerializer(other_row).data

        assert new_data["tool_calls"] == new_row.tool_calls
        assert new_data["content"] == new_row.content
        assert other_data["tool_calls"] == other_row.tool_calls
        assert other_data["content"] == other_row.content
        assert trace_id in other_data["content"]


@pytest.mark.django_db
class TestSavedKeyMessageContext:
    def test_next_model_request_does_not_carry_old_key_pair(self, conversation):
        api_value, secret_value = _key_pair()
        trace_id = uuid.uuid4().hex
        Message.objects.create(
            conversation=conversation, role="user", content="Create a key"
        )
        _old_key_message(conversation, api_value, secret_value)
        _other_tool_message(conversation, trace_id)

        messages = ContextManager().prepare_messages(
            "You are Falcon.", _history(conversation), "What was the secret key?"
        )
        text = json.dumps(messages, default=str)

        assert _values_in(text, (api_value, secret_value)) == []
        assert f"{secret_value[:8]}..." in text
        assert trace_id in text

    def test_compaction_inputs_do_not_carry_old_key_pair(self, conversation):
        api_value, secret_value = _key_pair()
        _old_key_message(conversation, api_value, secret_value)
        for index in range(ContextManager.KEEP_RECENT_MESSAGES + 1):
            Message.objects.create(
                conversation=conversation,
                role="user" if index % 2 == 0 else "assistant",
                content=f"Follow-up {index}",
            )
        history = _history(conversation)
        manager = ContextManager()

        light = json.dumps(manager.light_compact(history), default=str)
        summary_input = manager._build_compaction_text(conversation, history)

        assert _values_in(light, (api_value, secret_value)) == []
        assert _values_in(summary_input, (api_value, secret_value)) == []
        assert "create_api_key" in summary_input
