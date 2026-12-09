"""Prompt chat settlement while the prompt model is still generating."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from django.utils import timezone

from simulate.models import CallExecution
from simulate.services import test_executor
from simulate.tests.test_prompt_chat_receipt_recovery import (
    _deliver_in_thread,
    _registered_delivery,
    journal,
    scheduled_sweep,
)
from simulate.tests.test_prompt_chat_usage import (
    _ExampleWorkerLost,
    _deliver_receipt_activity,
    _dispatch,
    _expected_event_id,
    _receipts,
    prompt_call,
    receipt_conversation,
    record_text_events,
)

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("worker_lost", [False, True], ids=["reply-arrives", "reply-lost"])
def test_api_cancel_sweep_waits_for_inflight_prompt_model_reply(
    monkeypatch, auth_client, prompt_call, receipt_conversation, record_text_events,
    scheduled_sweep, worker_lost,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "synthetic-cancel-during-prompt"
    prompt_inflight, release_prompt = Event(), Event()

    def pause_prompt_reply():
        prompt_inflight.set()
        assert release_prompt.wait(15)
        if worker_lost:
            raise _ExampleWorkerLost

    receipt_conversation.on_response = pause_prompt_reply
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_deliver_in_thread, _deliver_receipt_activity, dispatch, run)
        try:
            assert prompt_inflight.wait(15)
            response = auth_client.post(
                f"/simulate/test-executions/{prompt_call.test_execution_id}/cancel/",
                {}, format="json",
            )
            assert response.status_code == 200, response.content
            scheduled_sweep()
            early = [event.amount for event in events]
        finally:
            release_prompt.set()
        if worker_lost:
            with pytest.raises(_ExampleWorkerLost):
                pending.result(timeout=15)
        else:
            assert pending.result(timeout=15) is False

    if worker_lost:
        expired = timezone.now() + timedelta(seconds=test_executor.PROMPT_CHAT_ACTIVITY_TIMEOUT + 1)
        monkeypatch.setattr(timezone, "now", lambda: expired)
    scheduled_sweep()
    scheduled_sweep()
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED
    later = [(event.event_id, event.amount, event.properties["turns"]) for event in events]
    amount, turns = (1.0, 1) if worker_lost else (10.0, 2)
    expected = (_expected_event_id(prompt_call, run), amount, turns)
    assert (early, later) == ([], [expected]), _receipts(prompt_call)


def test_sweep_includes_live_prompt_reply_after_reservation_expires(
    monkeypatch, auth_client, prompt_call, receipt_conversation, record_text_events,
    scheduled_sweep,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "synthetic-late-model-reply"
    entered, release = Event(), Event()

    def pause_prompt_reply():
        entered.set()
        assert release.wait(15)

    receipt_conversation.on_response = pause_prompt_reply
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_deliver_in_thread, _registered_delivery, dispatch, run, 1)
        try:
            assert entered.wait(15)
            response = auth_client.post(
                f"/simulate/test-executions/{prompt_call.test_execution_id}/cancel/",
                {}, format="json",
            )
            assert response.status_code == 200, response.content
            assert scheduled_sweep()["scanned"] == 0
            after_lease = timezone.now() + timedelta(
                seconds=test_executor.PROMPT_CHAT_ACTIVITY_TIMEOUT + 1
            )
            monkeypatch.setattr(timezone, "now", lambda: after_lease)
            scheduled_sweep()
        finally:
            release.set()
        assert pending.result(timeout=15) is False

    scheduled_sweep()
    assert [(event.event_id, event.amount, event.properties["turns"]) for event in events] == [
        (_expected_event_id(prompt_call, run), 10.0, 2)
    ], (journal(prompt_call), _receipts(prompt_call))


def test_sweep_recovers_after_abandoned_send_liveness_expires(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "synthetic-lost-live-worker"
    update = test_executor.PromptChatUsage._update_send_liveness

    def skip_exit_cleanup(usage, call, stopped, *, release=False):
        if not release:
            update(usage, call, stopped)

    def lose_worker():
        # A process kill leaves the last durable heartbeat intact.
        raise _ExampleWorkerLost

    monkeypatch.setattr(test_executor.PromptChatUsage, "_update_send_liveness", skip_exit_cleanup)
    receipt_conversation.on_response = lose_worker
    with pytest.raises(_ExampleWorkerLost):
        _registered_delivery(dispatch, run, 1)
    CallExecution.objects.filter(pk=prompt_call.pk).update(status=CallExecution.CallStatus.CANCELLED)
    (attempt,) = journal(prompt_call).values()
    (live_until,) = attempt["live_sends"].values()
    past_deadline = timezone.now() + timedelta(seconds=test_executor.PROMPT_CHAT_ACTIVITY_TIMEOUT + 1)
    monkeypatch.setattr(timezone, "now", lambda: past_deadline)
    assert scheduled_sweep() == {"scanned": 1, "publish_failures": 0}
    assert not events

    monkeypatch.setattr(test_executor, "_prompt_chat_db_time", lambda: live_until + 1)
    scheduled_sweep()
    scheduled_sweep()
    assert [(event.event_id, event.amount, event.properties["turns"]) for event in events] == [
        (_expected_event_id(prompt_call, run), 1.0, 1)
    ]


def test_blocked_prompt_reply_renews_its_liveness_lease(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "synthetic-renewed-model-reply"
    entered, release, renewing = Event(), Event(), Event()
    monkeypatch.setattr(test_executor, "_PROMPT_CHAT_LIVENESS_INTERVAL", 0.05)

    def pause_prompt_reply():
        entered.set()
        assert release.wait(15)

    receipt_conversation.on_response = pause_prompt_reply
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_deliver_in_thread, _registered_delivery, dispatch, run, 1)
        try:
            assert entered.wait(15)
            CallExecution.objects.filter(pk=prompt_call.pk).update(
                status=CallExecution.CallStatus.CANCELLED
            )
            (attempt,) = journal(prompt_call).values()
            (initial_expiry,) = attempt["live_sends"].values()
            past_deadline = timezone.now() + timedelta(
                seconds=test_executor.PROMPT_CHAT_ACTIVITY_TIMEOUT + 1
            )
            monkeypatch.setattr(timezone, "now", lambda: past_deadline)

            def past_initial_lease():
                # The heartbeat has the call lock while it reads this clock.
                renewing.set()
                return initial_expiry + 1

            monkeypatch.setattr(test_executor, "_prompt_chat_db_time", past_initial_lease)
            assert renewing.wait(15)
            assert scheduled_sweep()["scanned"] == 1
            assert not events
            (attempt,) = journal(prompt_call).values()
            assert list(attempt["live_sends"].values()) == [
                initial_expiry + 1 + test_executor._PROMPT_CHAT_LIVENESS_TTL
            ]
        finally:
            release.set()
        assert pending.result(timeout=15) is False

    scheduled_sweep()
    assert [(event.event_id, event.amount, event.properties["turns"]) for event in events] == [
        (_expected_event_id(prompt_call, run), 10.0, 2)
    ]
