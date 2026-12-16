"""The history Falcon chat hands the model is the newest messages, oldest first."""

from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Message


def _consumer(user, workspace):
    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = user.organization
    consumer.workspace = workspace
    return consumer


def _add_messages(conversation, count):
    start = timezone.now() - timedelta(hours=1)
    for index in range(count):
        message = Message.objects.create(
            conversation=conversation,
            role="user" if index % 2 == 0 else "assistant",
            content=f"m{index}",
        )
        # created_at is set on insert; spread the rows so the order is exact.
        Message.objects.filter(pk=message.pk).update(
            created_at=start + timedelta(seconds=index)
        )


@pytest.mark.django_db(transaction=True)
def test_history_is_the_newest_thirty_in_chronological_order(
    user, workspace, conversation
):
    _add_messages(conversation, 40)

    loaded, history = async_to_sync(
        _consumer(user, workspace)._get_conversation_and_history
    )(conversation.id)

    assert loaded.id == conversation.id
    assert [m["content"] for m in history] == [f"m{i}" for i in range(10, 40)]
    assert set(history[0]) == {"role", "content", "tool_calls", "files"}


@pytest.mark.django_db(transaction=True)
def test_short_history_is_returned_whole_and_in_order(user, workspace, conversation):
    _add_messages(conversation, 5)

    _, history = async_to_sync(
        _consumer(user, workspace)._get_conversation_and_history
    )(conversation.id)

    assert [m["content"] for m in history] == [f"m{i}" for i in range(5)]


@pytest.mark.django_db(transaction=True)
def test_history_excludes_just_saved_user_message(user, workspace, conversation):
    _add_messages(conversation, 30)
    consumer = _consumer(user, workspace)
    current = async_to_sync(consumer._save_user_message)(conversation.id, "current")

    _, history = async_to_sync(consumer._get_conversation_and_history)(
        conversation.id, user_message_id=current.id
    )

    assert [m["content"] for m in history] == [f"m{i}" for i in range(30)]
