"""The one way to write into a chat's metadata, when somebody else holds its row."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager

import pytest
from django.db import OperationalError, connections, transaction

from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai import agent, chat_metadata
from ee.falcon_ai.agent import (
    QUESTION_NOT_STORED,
    QUESTION_WITHOUT_ANSWER,
    AgentLoop,
)
from ee.falcon_ai.chat_metadata import ChatIsGone, change_stored_metadata
from ee.falcon_ai.models import Conversation
from ee.falcon_ai.tests.test_held_calls_state import _load, _play
from ee.falcon_ai.tests.test_one_question_per_request import DELETE
from ee.falcon_ai.tests.test_one_question_per_request import calls as calls
from ee.falcon_ai.tests.test_v2_turn import V2

pytestmark = pytest.mark.django_db(transaction=True)
BOTH = pytest.mark.parametrize("engine", [EngineChoice(), V2], ids=["old", "v2"])


@contextmanager
def held_from_outside(conversation):
    """Somebody else has the row of this chat in a long transaction."""
    held, free = threading.Event(), threading.Event()

    def hold():
        try:
            with transaction.atomic():
                rows = Conversation.no_workspace_objects.select_for_update(no_key=True)
                rows.get(pk=conversation.pk)
                held.set()
                free.wait(20)
        finally:
            connections.close_all()

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(10)
    try:
        yield
    finally:
        free.set()
        thread.join()


def add(metadata):
    metadata["new"] = 1


def test_nobody_waits_long_for_a_row(conversation, monkeypatch):
    monkeypatch.setattr(chat_metadata, "LOCK_SECONDS", 0.2)
    with held_from_outside(conversation):
        started = time.monotonic()
        with pytest.raises(OperationalError):
            change_stored_metadata(conversation.pk, add)
        assert time.monotonic() - started < 5
    # The limit was that of one transaction, and the row is free again.
    with connections["default"].cursor() as cursor:
        cursor.execute("SHOW lock_timeout")
        assert cursor.fetchone() == ("0",)
    assert change_stored_metadata(conversation.pk, add) == (None, {"new": 1})
    assert _load(conversation).metadata == {"new": 1}


def test_a_chat_that_is_gone_takes_nothing(conversation):
    Conversation.no_workspace_objects.filter(pk=conversation.pk).delete()
    with pytest.raises(ChatIsGone):
        change_stored_metadata(conversation.pk, add)


def test_a_character_postgres_refuses_loses_no_question(conversation):
    def ask(metadata):
        metadata["question"] = {"text": "a\0b \ud83d", "score": float("nan")}

    _, stored = change_stored_metadata(conversation.pk, ask)
    assert stored == {"question": {"text": "ab \ufffd", "score": None}}
    assert _load(conversation).metadata == stored


@BOTH
def test_a_question_that_cannot_be_stored_is_not_asked(
    falcon_context, conversation, calls, monkeypatch, engine
):
    monkeypatch.setattr(AgentLoop, "engine_choice", engine)
    monkeypatch.setattr(chat_metadata, "LOCK_SECONDS", 0.2)
    script = (("", [DELETE]), ("I could not ask you.", []))
    with held_from_outside(conversation):
        reply = _play(falcon_context, _load(conversation), "Tidy up", [], *script)
    assert calls.ran == []
    assert (reply["finish_reason"], reply["content"]) == ("stop", script[1][0])
    assert reply["tool_calls"][0]["result_full"] == QUESTION_NOT_STORED


@BOTH
def test_a_question_on_the_screen_that_was_not_stored_says_so(
    falcon_context, conversation, calls, monkeypatch, engine
):
    monkeypatch.setattr(AgentLoop, "engine_choice", engine)

    def busy(*_args, **_kwargs):
        raise OperationalError("canceling statement due to lock timeout")

    with monkeypatch.context() as patched:
        patched.setattr(agent, "open_question", busy)
        chat = _load(conversation)
        reply = _play(falcon_context, chat, "Tidy up", [], ("", [DELETE]))
    assert reply["finish_reason"] == "stop"
    assert "Confirmation required" in reply["content"]
    assert reply["content"].endswith(QUESTION_WITHOUT_ANSWER)
    # And it is so: a yes runs nothing, and brings the question.
    again = _play(falcon_context, _load(conversation), "yes", [], ("", [DELETE]))
    assert calls.ran == []
    assert again["finish_reason"] == "confirmation_required"
