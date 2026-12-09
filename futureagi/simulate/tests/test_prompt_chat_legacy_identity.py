"""Call-ID-only deliveries retain their original prompt chat usage identity."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from simulate.tasks import chat_sim as chat_tasks
from simulate.tests.test_prompt_chat_receipt_recovery import (
    _deliver_in_thread,
    _registered_delivery,
    journal,
    scheduled_sweep,
)
from simulate.tests.test_prompt_chat_usage import (
    _ExampleWorkerLost,
    _deliver_receipt_activity,
    _expected_event_id,
    _receipts,
    prompt_call,
    receipt_conversation,
    record_text_events,
)

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]


def test_legacy_dispatch_retains_identity_when_an_overlapping_delivery_can_read_run(
    prompt_call, receipt_conversation, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    payload = {"args": [str(prompt_call.pk)], "kwargs": {}}
    first_at_send, release_first = Event(), Event()
    send = receipt_conversation.provider.send_message

    def pause_original_session(**kwargs):
        if kwargs["session_id"] == "provider-session-1":
            first_at_send.set()
            assert release_first.wait(15)
        return send(**kwargs)

    receipt_conversation.provider.send_message = pause_original_session
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_deliver_in_thread, _deliver_receipt_activity, payload, None)
        try:
            assert first_at_send.wait(15)
            assert _deliver_receipt_activity(payload, "synthetic-legacy-readable-run") is True
        finally:
            release_first.set()
        assert first.result(timeout=15) is False

    scheduled_sweep()
    accepted = {event.event_id: (event.amount, event.properties["turns"]) for event in events}
    assert list(accepted.values()) == [(10.0, 2)], _receipts(prompt_call)


def test_claimless_retry_recovers_original_event_when_run_becomes_unreadable(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    payload = {"args": [str(prompt_call.pk)], "kwargs": {}}
    run = "synthetic-legacy-run-before-loss"
    receipt_conversation.ending = "continue"

    def exit_before_transcript(*args, **kwargs):
        raise _ExampleWorkerLost

    with monkeypatch.context() as loss:
        loss.setattr(chat_tasks, "store_chat_messages", exit_before_transcript)
        with pytest.raises(_ExampleWorkerLost):
            _registered_delivery(payload, run, 1)
    (original,) = journal(prompt_call).values()
    assert original["turns"]["1"] == {"amount": 9, "turns": 1}
    assert _receipts(prompt_call) == {}

    receipt_conversation.ending = "simulator"
    assert _registered_delivery(payload, "", 2) is True
    scheduled_sweep()
    accepted = {event.event_id: (event.amount, event.properties["turns"]) for event in events}
    assert accepted == {_expected_event_id(prompt_call, run): (10.0, 2)}, _receipts(prompt_call)
