"""Receipt fences across overlapping prompt chat activity deliveries."""

from concurrent.futures import ThreadPoolExecutor
from itertools import count
from threading import Event
from types import SimpleNamespace

import pytest

from simulate.services.test_executor import PROMPT_CHAT_USAGE_RUN_KEY
from simulate.tasks import chat_sim as chat_tasks
from simulate.tests.test_prompt_chat_receipt_recovery import (
    _deliver_in_thread,
    _registered_delivery,
    scheduled_sweep,
)
from simulate.tests.test_prompt_chat_usage import (
    _dispatch,
    _ExampleWorkerLost,
    _expected_event_id,
    _receipts,
    prompt_call,
    receipt_conversation,
    record_text_events,
)

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]


def test_finalizer_waits_for_overlapping_prompt_model_reply(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "example-in-flight-prompt-reply"
    model_called, release_reply = Event(), Event()
    store = chat_tasks.store_chat_messages
    send = receipt_conversation.provider.send_message

    def lose_initial_worker(*args, **kwargs):
        assert store(*args, **kwargs) is True
        raise _ExampleWorkerLost

    def simulator(**kwargs):
        response = send(**kwargs)
        response.has_chat_ended = kwargs["session_id"] == "provider-session-2"
        return response

    def adapter(call, **kwargs):
        session = call.call_metadata["chat_session_id"]

        def respond(history):
            if session == "provider-session-2":
                model_called.set()
                assert release_reply.wait(15)
            return {"content": "" if session == "provider-session-3" else "a a a"}

        return SimpleNamespace(generate_response=respond)

    monkeypatch.setattr(receipt_conversation.provider, "send_message", simulator)
    monkeypatch.setattr(
        "simulate.services.prompt_based_agent_adapter.create_adapter_from_call_execution", adapter,
    )
    with monkeypatch.context() as loss:
        loss.setattr(chat_tasks, "store_chat_messages", lose_initial_worker)
        with pytest.raises(_ExampleWorkerLost):
            _registered_delivery(dispatch, run, 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_deliver_in_thread, _registered_delivery, dispatch, run, 2)
        try:
            assert model_called.wait(15)
            assert _registered_delivery(dispatch, run, 3) is True
            scheduled_sweep()
            early = _receipts(prompt_call)
        finally:
            release_reply.set()
        assert pending.result(timeout=15) is False
    scheduled_sweep()
    assert (early, [(e.event_id, e.amount, e.properties["turns"]) for e in events]) == (
        {}, [(_expected_event_id(prompt_call, run), 19.0, 3)]
    )


def test_stale_opening_cannot_freeze_after_run_adoption(
    prompt_call, receipt_conversation, record_text_events,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "example-run-adopted-during-open"
    old_opening, new_opening = Event(), Event()
    release_old, release_new = Event(), Event()
    provider_create = receipt_conversation.provider.create_session
    create_session = provider_create.side_effect
    sessions = count(1)

    def pause_opening(**kwargs):
        if next(sessions) == 1:
            old_opening.set()
            assert release_old.wait(15)
        else:
            new_opening.set()
            assert release_new.wait(15)
        return create_session(**kwargs)

    provider_create.side_effect = pause_opening
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            older = pool.submit(_deliver_in_thread, _registered_delivery, dispatch, "", 1)
            assert old_opening.wait(15)
            newer = pool.submit(_deliver_in_thread, _registered_delivery, dispatch, run, 2)
            assert new_opening.wait(15)
            prompt_call.refresh_from_db()
            assert prompt_call.call_metadata[PROMPT_CHAT_USAGE_RUN_KEY] == run
            assert "chat_session_id" not in prompt_call.call_metadata
            release_old.set()
            assert older.result(timeout=15) is False
            early = _receipts(prompt_call)
        finally:
            release_old.set()
            release_new.set()
        assert newer.result(timeout=15) is True

    assert (early, [(e.event_id, e.amount, e.properties["turns"]) for e in events]) == (
        {}, [(_expected_event_id(prompt_call, run), 10.0, 2)]
    )
