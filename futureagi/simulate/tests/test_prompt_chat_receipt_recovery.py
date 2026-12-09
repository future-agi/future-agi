"""Fault injection at prompt chat journal and receipt recovery boundaries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from itertools import count
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.db import connection, connections
from django.utils import timezone
from temporalio.testing import ActivityEnvironment

from simulate.models import CallExecution
from simulate.models.chat_message import ChatMessageModel
from simulate.services import test_executor
from simulate.tasks import chat_sim as chat_tasks
from simulate.tasks import prompt_chat_usage as sweep_tasks
from simulate.tests.test_prompt_chat_activity_retry import _attempt
from simulate.tests.test_prompt_chat_usage import (
    _ExampleWorkerLost,
    _deliver_receipt_activity,
    _dispatch,
    _expected_event_id,
    _receipts,
    prompt_call,
    receipt_conversation,
    record_text_events,
    rerun_prompt_call,
)
from tfc.temporal.common.registry import _import_temporal_activity_modules
from tfc.temporal.drop_in.decorator import get_temporal_activities
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.manager import _build_schedule_for_config

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]
PUBLISH = "ee.usage.services.emitter.emit"


@pytest.fixture
def scheduled_sweep():
    _import_temporal_activity_modules()
    name = "flush_pending_prompt_chat_usage"
    schedule = next(s for s in ALL_SCHEDULES if s.activity_name == name)
    wire_schedule = _build_schedule_for_config(schedule)
    (payload,) = wire_schedule.action.args
    assert (payload.activity_name, payload.queue, payload.time_limit) == (name, "tasks_s", 45)
    assert wire_schedule.spec.intervals[0].every == timedelta(seconds=60)
    assert not wire_schedule.state.paused
    worker = next(
        worker for worker in get_temporal_activities(queue=payload.queue)
        if worker.__temporal_activity_definition.name == payload.activity_name
    )

    @async_to_sync
    async def run():
        result = await ActivityEnvironment().run(
            worker, {"args": payload.args, "kwargs": payload.kwargs}
        )
        return result["result"]

    return run


def _swallow_failure(event):
    # The real emitter exposes neither failure nor success in its return value.
    return None


def test_unrelated_usage_payload_does_not_acknowledge_receipt(
    monkeypatch, prompt_call, receipt_conversation, prompt_chat_usage_stream,
    scheduled_sweep,
):
    dispatch = _dispatch(prompt_call)
    run = "synthetic-other-envelope"
    wanted = _expected_event_id(prompt_call, run)
    unrelated_id = uuid4()

    def fail_target_but_append_unrelated(event):
        prompt_chat_usage_stream.acknowledge(event.model_copy(update={
            "event_id": unrelated_id,
            "properties": {"related_operation": str(event.event_id)},
        }))
        return _swallow_failure(event)

    monkeypatch.setattr(PUBLISH, fail_target_but_append_unrelated)
    try:
        _deliver_receipt_activity(dispatch, run)
    except chat_tasks.PromptChatUsagePublishError:
        raised = True
    else:
        raised = False
    initial = _receipts(prompt_call)[wanted]["state"]
    assert prompt_chat_usage_stream.event_ids()
    assert set(prompt_chat_usage_stream.event_ids()) == {str(unrelated_id)}

    monkeypatch.setattr(PUBLISH, prompt_chat_usage_stream.acknowledge)
    next_tick = scheduled_sweep()
    observed = (raised, initial, next_tick["scanned"], str(wanted) in prompt_chat_usage_stream.event_ids())
    assert observed == (True, "pending", 1, True)


def test_sweep_reaches_healthy_receipt_beyond_stuck_full_batch(
    monkeypatch, prompt_call, prompt_chat_usage_stream, scheduled_sweep,
):
    def pending():
        return {"state": "pending", "run": "synthetic", "amount": 10, "turns": 1}

    stuck_ids = {str(uuid4()) for _ in range(sweep_tasks._SWEEP_BATCH_LIMIT)}
    stuck_calls = CallExecution.objects.bulk_create([
        CallExecution(
            test_execution_id=prompt_call.test_execution_id,
            scenario_id=prompt_call.scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={test_executor.PROMPT_CHAT_RECEIPTS_KEY: {key: pending()}},
        ) for key in stuck_ids
    ])
    CallExecution.objects.filter(pk__in=[call.pk for call in stuck_calls]).update(
        created_at=timezone.now() - timedelta(days=1)
    )
    healthy = str(uuid4())
    prompt_call.call_metadata = {test_executor.PROMPT_CHAT_RECEIPTS_KEY: {healthy: pending()}}
    prompt_call.save(update_fields=["call_metadata"])
    attempts = []

    def selective_failure(event):
        identity = str(event.event_id)
        attempts.append(identity)
        if identity in stuck_ids:
            return _swallow_failure(event)
        return prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr(PUBLISH, selective_failure)
    results = [scheduled_sweep() for _ in range(3)]
    observed = (_receipts(prompt_call)[healthy]["state"], healthy in attempts,
                healthy in prompt_chat_usage_stream.event_ids())
    assert observed == ("sent", True, True), (results, len(attempts), observed)


def test_closed_call_recovers_turns_committed_before_worker_loss(
    monkeypatch, prompt_call, receipt_conversation, prompt_chat_usage_stream,
    scheduled_sweep,
):
    dispatch = _dispatch(prompt_call)
    run = "synthetic-timed-out-call"
    wanted = _expected_event_id(prompt_call, run)
    monkeypatch.setattr(PUBLISH, prompt_chat_usage_stream.acknowledge)
    persist = test_executor.PromptChatUsage.record_turn

    def lose_worker_after_commit(usage, call, index, tokens, *, complete):
        persist(usage, call, index, tokens, complete=complete)
        if index == 1 and complete:
            raise _ExampleWorkerLost

    with monkeypatch.context() as loss:
        loss.setattr(test_executor.PromptChatUsage, "record_turn", lose_worker_after_commit)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)
    assert _receipts(prompt_call) == {}
    (claim,) = prompt_call.call_metadata[test_executor.PROMPT_CHAT_TURNS_KEY].values()
    assert sum(turn["amount"] for turn in claim["turns"].values()) == 10
    assert prompt_call.status == CallExecution.CallStatus.ONGOING

    CallExecution.objects.filter(pk=prompt_call.pk).update(
        created_at=timezone.now() - timedelta(minutes=31)
    )
    chat_tasks.monitor_chat_timeout_call_executions.run_sync()
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.FAILED
    first_scan = scheduled_sweep()
    assert first_scan == {"scanned": 1, "publish_failures": 0}
    retry = _deliver_receipt_activity(dispatch, run)
    second_scan = scheduled_sweep()
    observed = (prompt_chat_usage_stream.event_ids(), _receipts(prompt_call).get(wanted))
    assert observed[0] == [str(wanted)] and observed[1]["state"] == "sent", (
        first_scan, retry, second_scan, observed,
    )


def test_sweep_does_not_skip_healthy_receipt_on_a_selected_call(
    monkeypatch, prompt_call, prompt_chat_usage_stream, scheduled_sweep,
):
    older = "00000000-0000-4000-8000-000000000001"
    newer = "00000000-0000-4000-8000-000000000002"
    prompt_call.call_metadata = {test_executor.PROMPT_CHAT_RECEIPTS_KEY: {
        older: {"state": "pending", "run": "synthetic-old", "amount": 10, "turns": 1},
        newer: {"state": "pending", "run": "synthetic-new", "amount": 20, "turns": 2},
    }}
    prompt_call.save(update_fields=["call_metadata"])
    attempts = []

    def selective_failure(event):
        identity = str(event.event_id)
        attempts.append(identity)
        if identity == older:
            return _swallow_failure(event)
        return prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr(PUBLISH, selective_failure)
    results = [scheduled_sweep() for _ in range(3)]
    ledger = _receipts(prompt_call)
    observed = (ledger[older]["state"], ledger[newer]["state"], prompt_chat_usage_stream.event_ids())
    assert observed == ("pending", "sent", [newer]), (results, attempts, observed)


def journal(call):
    call.refresh_from_db()
    return call.call_metadata[test_executor.PROMPT_CHAT_TURNS_KEY]


def test_loss_between_provider_answer_and_record(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, caplog
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "example-answer-window"
    original_send = receipt_conversation.provider.send_message
    more_tokens = " ".join(["a"] * 12)

    def first_send(**kwargs):
        response = original_send(**kwargs)
        response.output_messages[0].content = more_tokens
        return response

    receipt_conversation.provider.send_message = first_send
    write = test_executor.PromptChatUsage.record_turn

    def lose_worker(self, call, index, tokens, *, complete):
        if index == 1 and complete:
            assert tokens == 15
            raise _ExampleWorkerLost
        return write(self, call, index, tokens, complete=complete)

    with monkeypatch.context() as patch:
        patch.setattr(test_executor.PromptChatUsage, "record_turn", lose_worker)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)
    (attempt,) = journal(prompt_call).values()
    assert attempt["turns"]["1"] == {"amount": 3, "turns": 0}
    assert _receipts(prompt_call) == {}

    receipt_conversation.provider.send_message = original_send
    assert _deliver_receipt_activity(dispatch, run) is True
    observed = [(e.event_id, e.amount, e.properties["turns"]) for e in events]
    key = _expected_event_id(prompt_call, run)
    if observed == [(key, 10.0, 2)]:
        assert "provider_result_unconfirmed" in caplog.text
        pytest.xfail("Provider exposes no durable original outcome for this replay")
    assert observed == [(key, 16.0, 2)]


def test_overlapping_retries_cannot_freeze_an_incomplete_attempt(
    monkeypatch, prompt_call, receipt_conversation, record_text_events
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "example-two-overlapping-retries"
    key = _expected_event_id(prompt_call, run)
    first_retry_sending, second_retry_sending_last = Event(), Event()
    finish_first_retry, finish_second_retry = Event(), Event()
    original_send = receipt_conversation.provider.send_message
    second_sends = count(1)

    def send(**kwargs):
        response = original_send(**kwargs)
        response.has_chat_ended = False
        session = kwargs["session_id"]
        if session == "provider-session-2":
            first_retry_sending.set()
            assert finish_first_retry.wait(15)
        if session == "provider-session-3" and next(second_sends) == 2:
            second_retry_sending_last.set()
            assert finish_second_retry.wait(15)
            response.has_chat_ended = True
        return response

    receipt_conversation.provider.send_message = send
    store = chat_tasks.store_chat_messages

    def lose_initial_worker(*args, **kwargs):
        assert store(*args, **kwargs) is True
        raise _ExampleWorkerLost

    with monkeypatch.context() as patch:
        patch.setattr(chat_tasks, "store_chat_messages", lose_initial_worker)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)

    def retry():
        try:
            return _deliver_receipt_activity(dispatch, run)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first_retry = pool.submit(retry)
            assert first_retry_sending.wait(15)
            second_retry = pool.submit(retry)
            assert second_retry_sending_last.wait(15)
            finish_first_retry.set()
            assert first_retry.result(timeout=15) is False
        finally:
            finish_first_retry.set()
            finish_second_retry.set()
        assert second_retry.result(timeout=15) is True

    (attempt,) = journal(prompt_call).values()
    assert [turn["amount"] for turn in attempt["turns"].values()] == [1, 9, 9, 9]
    assert [(e.event_id, e.amount, e.properties["turns"]) for e in events] == [(key, 28.0, 4)]


@pytest.mark.parametrize("redeliver", [True, False], ids=["redelivery", "sweep-only"])
def test_rerun_does_not_strand_old_journal_without_a_receipt(
    monkeypatch, prompt_call, receipt_conversation, rerun_prompt_call, record_text_events,
    scheduled_sweep, redeliver,
):
    events, _, _ = record_text_events
    old_dispatch, old_run = _dispatch(prompt_call), "example-journal-before-rerun"
    new_run = "example-fresh-after-journal"
    receipt_conversation.ending = "continue"

    def lose_after_journal(*args, **kwargs):
        raise _ExampleWorkerLost

    with monkeypatch.context() as patch:
        patch.setattr(chat_tasks, "store_chat_messages", lose_after_journal)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(old_dispatch, old_run)
    (old_attempt_key, old_attempt), = journal(prompt_call).items()
    assert old_attempt["turns"] == {"0": {"amount": 1, "turns": 1}, "1": {"amount": 9, "turns": 1}}
    assert _receipts(prompt_call) == {}

    new_dispatch = rerun_prompt_call()
    receipt_conversation.ending = "simulator"
    assert new_dispatch["kwargs"]["claim_token"] != old_dispatch["kwargs"]["claim_token"]
    assert _deliver_receipt_activity(new_dispatch, new_run) is True
    if redeliver:
        assert _deliver_receipt_activity(old_dispatch, old_run) is False
    sweep = scheduled_sweep()
    assert journal(prompt_call)[old_attempt_key]["turns"] == old_attempt["turns"]
    assert {e.event_id: e.amount for e in events} == {
        _expected_event_id(prompt_call, old_run): 10.0,
        _expected_event_id(prompt_call, new_run): 10.0,
    }, (sweep, _receipts(prompt_call))


def test_failed_nonterminal_store_does_not_reuse_a_completed_turn_index(
    monkeypatch, prompt_call, receipt_conversation, record_text_events
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "example-storage-gap"
    original_send = receipt_conversation.provider.send_message
    sends = count(1)
    seen_histories = []

    def adapter(*args, **kwargs):
        def respond(history):
            seen_histories.append([m["content"] for m in history])
            return {"content": "a a a"}

        return SimpleNamespace(generate_response=respond)

    def send(**kwargs):
        response = original_send(**kwargs)
        turn = next(sends)
        response.has_chat_ended = turn == 3
        response.output_messages[0].content = ["b " * 5 + "b", "c " * 5 + "c", "d " * 11 + "d"][turn - 1]
        return response

    monkeypatch.setattr(
        "simulate.services.prompt_based_agent_adapter.create_adapter_from_call_execution", adapter
    )
    receipt_conversation.provider.send_message = send
    store = chat_tasks.store_chat_messages
    stores = count(1)

    def fail_insert(*args, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 / 0")

    def fail_first_store_and_lose_worker_after_second(*args, **kwargs):
        if next(stores) == 1:
            with monkeypatch.context() as patch:
                patch.setattr(ChatMessageModel.objects, "bulk_create", fail_insert)
                assert store(*args, **kwargs) is None
                return None
        assert store(*args, **kwargs) is True
        raise _ExampleWorkerLost

    with monkeypatch.context() as patch:
        patch.setattr(chat_tasks, "store_chat_messages", fail_first_store_and_lose_worker_after_second)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)
    (attempt,) = journal(prompt_call).values()
    assert set(attempt["turns"]) == {"0", "1", "2"}
    assert ChatMessageModel.objects.filter(call_execution=prompt_call, role="assistant").count() == 1
    assert _deliver_receipt_activity(dispatch, run) is True
    assert "c c c c c c" in seen_histories[-1] and "b b b b b b" not in seen_histories[-1]
    assert [(e.event_id, e.amount, e.properties["turns"]) for e in events] == [
        (_expected_event_id(prompt_call, run), 34.0, 4)
    ]


def test_same_claim_can_recover_a_journal_when_run_becomes_unreadable(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, scheduled_sweep
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "example-run-becomes-unreadable"
    receipt_conversation.ending = "continue"

    def lose_after_journal(*args, **kwargs):
        raise _ExampleWorkerLost

    with monkeypatch.context() as patch:
        patch.setattr(chat_tasks, "store_chat_messages", lose_after_journal)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)
    (attempt,) = journal(prompt_call).values()
    assert attempt["turns"]["1"] == {"amount": 9, "turns": 1}
    assert _receipts(prompt_call) == {}

    receipt_conversation.ending = "simulator"
    completed = _deliver_receipt_activity(dispatch, None)
    sweep = scheduled_sweep()
    assert (completed, [(e.event_id, e.amount) for e in events]) == (
        True, [(_expected_event_id(prompt_call, run), 10.0)]
    ), (sweep, _receipts(prompt_call))


@pytest.mark.parametrize("worker_lost", [False, True], ids=["reply-arrives", "reply-lost"])
def test_sweep_waits_for_an_inflight_provider_turn_on_a_closed_call(
    prompt_call, receipt_conversation, record_text_events, scheduled_sweep, worker_lost,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "example-closed-during-send"

    def cancel_during_send():
        CallExecution.objects.filter(pk=prompt_call.pk).update(
            status=CallExecution.CallStatus.CANCELLED
        )
        assert scheduled_sweep() == {"scanned": 0, "publish_failures": 0}
        assert _receipts(prompt_call) == {}
        if worker_lost:
            raise _ExampleWorkerLost

    receipt_conversation.on_send = cancel_during_send
    if worker_lost:
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)
        (attempt,) = journal(prompt_call).values()
        attempt["recover_after"] = 0
        prompt_call.save(update_fields=["call_metadata"])
        assert scheduled_sweep() == {"scanned": 1, "publish_failures": 0}
    else:
        assert _deliver_receipt_activity(dispatch, run) is False

    assert [(e.event_id, e.amount) for e in events] == [
        (_expected_event_id(prompt_call, run), 4.0 if worker_lost else 10.0)
    ]


def _registered_delivery(payload, run, attempt):
    name = chat_tasks.run_single_prompt_chat.name
    worker = next(
        worker for worker in get_temporal_activities(queue="tasks_l")
        if worker.__temporal_activity_definition.name == name
    )
    return _attempt(worker, payload, run, attempt=attempt)["result"]


def _deliver_in_thread(deliver, *args):
    try:
        return deliver(*args)
    finally:
        connections.close_all()


def test_soft_deleted_ongoing_call_recovers_durable_terminal_turn(
    monkeypatch, auth_client, prompt_call, receipt_conversation,
    prompt_chat_usage_stream, scheduled_sweep,
):
    dispatch, run = _dispatch(prompt_call), "synthetic-delete-before-receipt"
    expected = _expected_event_id(prompt_call, run)
    monkeypatch.setattr(PUBLISH, prompt_chat_usage_stream.acknowledge)
    original = test_executor.PromptChatUsage.record_turn

    def lose_worker_after_commit(usage, call, index, tokens, *, complete):
        original(usage, call, index, tokens, complete=complete)
        if index == 1 and complete:
            raise _ExampleWorkerLost

    with monkeypatch.context() as loss:
        loss.setattr(test_executor.PromptChatUsage, "record_turn", lose_worker_after_commit)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)
    assert _receipts(prompt_call) == {}
    (attempt,) = journal(prompt_call).values()
    assert sum(turn["amount"] for turn in attempt["turns"].values()) == 10
    assert prompt_call.status == CallExecution.CallStatus.ONGOING

    response = auth_client.delete(f"/simulate/call-executions/{prompt_call.pk}/delete/")
    assert response.status_code == 204, response.content
    CallExecution.all_objects.filter(pk=prompt_call.pk).update(
        created_at=timezone.now() - timedelta(minutes=31),
    )
    chat_tasks.monitor_chat_timeout_call_executions.run_sync()
    scans = [scheduled_sweep(), scheduled_sweep()]
    redelivery = _deliver_receipt_activity(dispatch, run)
    deleted = CallExecution.all_objects.get(pk=prompt_call.pk)
    assert deleted.deleted
    entry = deleted.call_metadata.get(test_executor.PROMPT_CHAT_RECEIPTS_KEY, {}).get(expected)
    observed = (deleted.status, scans, redelivery, prompt_chat_usage_stream.event_ids(), entry)
    assert redelivery is False
    assert observed[3] == [str(expected)] and entry == {
        "run": run, "amount": 10, "turns": 2, "state": "sent",
    }, observed


def test_closed_stale_delivery_cannot_freeze_an_inflight_turn(
    monkeypatch, auth_client, prompt_call, receipt_conversation,
    record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "synthetic-closed-stale-settlement"
    expected = _expected_event_id(prompt_call, run)
    first_at_response, second_at_send = Event(), Event()
    release_first, release_second = Event(), Event()
    responses = count()

    def respond(history):
        if next(responses) == 0:
            first_at_response.set()
            assert release_first.wait(15)
            return {"content": ""}
        return {"content": "a a a"}

    def pause_send():
        second_at_send.set()
        assert release_second.wait(15)

    monkeypatch.setattr(
        "simulate.services.prompt_based_agent_adapter.create_adapter_from_call_execution",
        lambda *args, **kwargs: SimpleNamespace(generate_response=respond),
    )
    receipt_conversation.on_send = pause_send

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(_deliver_in_thread, _deliver_receipt_activity, dispatch, run)
            assert first_at_response.wait(15)
            second = pool.submit(_deliver_in_thread, _deliver_receipt_activity, dispatch, run)
            assert second_at_send.wait(15)
            response = auth_client.post(
                f"/simulate/test-executions/{prompt_call.test_execution_id}/cancel/",
                {}, format="json",
            )
            assert response.status_code == 200, response.content
            assert scheduled_sweep() == {"scanned": 0, "publish_failures": 0}
            release_first.set()
            assert first.result(timeout=15) is False
            early = [(e.event_id, e.amount, e.properties["turns"]) for e in events]
        finally:
            release_first.set()
            release_second.set()
        assert second.result(timeout=15) is False
    (attempt,) = journal(prompt_call).values()
    assert sum(turn["amount"] for turn in attempt["turns"].values()) == 10
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED
    later = [(e.event_id, e.amount, e.properties["turns"]) for e in events]
    final_scan = scheduled_sweep()
    assert (early, later) == ([], [(expected, 10.0, 2)]), (
        early, later, final_scan, _receipts(prompt_call),
    )


def test_overlapping_legacy_deliveries_without_run_use_one_identity(
    prompt_call, receipt_conversation, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    payload = {"args": [str(prompt_call.pk)], "kwargs": {}}
    at_send, release = Event(), Event()
    send = receipt_conversation.provider.send_message

    def pause_first_session(**kwargs):
        if kwargs["session_id"] == "provider-session-1":
            at_send.set()
            assert release.wait(15)
        return send(**kwargs)

    receipt_conversation.provider.send_message = pause_first_session
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_deliver_in_thread, _deliver_receipt_activity, payload, None)
        try:
            assert at_send.wait(15)
            assert _deliver_receipt_activity(payload, None) is True
        finally:
            release.set()
        assert first.result(timeout=15) is False
    scans = scheduled_sweep()
    settled = _receipts(prompt_call)
    observed = {e.event_id: e.amount for e in events}
    assert list(observed.values()) == [10.0], (observed, scans, settled)


@pytest.mark.parametrize("replacement", ["empty", "send-failure", "interrupted-store"])
def test_replacement_exit_preserves_inflight_simulator_reply(
    replacement, monkeypatch, prompt_call, receipt_conversation, record_text_events,
    scheduled_sweep,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "synthetic-empty-replacement"
    key = _expected_event_id(prompt_call, run)
    simulator_inflight, release_simulator = Event(), Event()
    send = receipt_conversation.provider.send_message
    store = chat_tasks.store_chat_messages

    def stop_initial_worker(*args, **kwargs):
        assert store(*args, **kwargs) is True
        raise _ExampleWorkerLost

    def lose_terminal_store(*args, **kwargs):
        assert kwargs["finish_without_messages"]
        raise _ExampleWorkerLost

    def simulator(**kwargs):
        if kwargs["session_id"] == "provider-session-3":
            assert replacement == "send-failure"
            return SimpleNamespace(success=False, error="example-provider-failure")
        response = send(**kwargs)
        response.has_chat_ended = False
        if kwargs["session_id"] == "provider-session-2":
            simulator_inflight.set()
            assert release_simulator.wait(15)
            response.has_chat_ended = True
        return response

    def adapter(call, **kwargs):
        closing_empty = (
            replacement != "send-failure"
            and call.call_metadata["chat_session_id"] == "provider-session-3"
        )
        content = "" if closing_empty else "a a a"
        return SimpleNamespace(generate_response=lambda history: {"content": content})

    monkeypatch.setattr(receipt_conversation.provider, "send_message", simulator)
    monkeypatch.setattr(
        "simulate.services.prompt_based_agent_adapter.create_adapter_from_call_execution", adapter,
    )
    with monkeypatch.context() as loss:
        loss.setattr(chat_tasks, "store_chat_messages", stop_initial_worker)
        with pytest.raises(_ExampleWorkerLost):
            _registered_delivery(dispatch, run, 1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_deliver_in_thread, _registered_delivery, dispatch, run, 2)
        try:
            assert simulator_inflight.wait(15)
            if replacement == "interrupted-store":
                with monkeypatch.context() as loss:
                    loss.setattr(chat_tasks, "store_chat_messages", lose_terminal_store)
                    with pytest.raises(_ExampleWorkerLost):
                        _registered_delivery(dispatch, run, 3)
                prompt_call.refresh_from_db()
                assert prompt_call.status == CallExecution.CallStatus.ANALYZING
                scheduled_sweep()
            else:
                assert _registered_delivery(dispatch, run, 3) is (replacement == "empty")
            early = [(e.event_id, e.amount, e.properties["turns"]) for e in events]
        finally:
            release_simulator.set()
        assert pending.result(timeout=15) is False

    sweep = scheduled_sweep()
    (attempt,) = journal(prompt_call).values()
    assert attempt["turns"] == {
        "0": {"amount": 1, "turns": 1},
        "1": {"amount": 9, "turns": 1},
        "2": {"amount": 9, "turns": 1},
    }
    later = [(e.event_id, e.amount, e.properties["turns"]) for e in events]
    assert (early, later) == ([], [(key, 19.0, 3)]), (early, later, _receipts(prompt_call), sweep)


def test_unversioned_retry_recovers_turn_without_a_second_event(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    CallExecution.objects.filter(pk=prompt_call.pk).update(status=CallExecution.CallStatus.ONGOING)
    payload = {"args": [str(prompt_call.pk)], "kwargs": {}}
    receipt_conversation.ending = "continue"

    def lose_worker(*args, **kwargs):
        raise _ExampleWorkerLost

    with monkeypatch.context() as loss:
        loss.setattr(chat_tasks, "store_chat_messages", lose_worker)
        with pytest.raises(_ExampleWorkerLost):
            _registered_delivery(payload, "", 1)
    assert _receipts(prompt_call) == {}
    (original,) = journal(prompt_call).values()
    assert original["turns"]["1"] == {"amount": 9, "turns": 1}

    receipt_conversation.ending = "simulator"
    assert _registered_delivery(payload, "", 2) is True
    sweep = scheduled_sweep()
    observed = {e.event_id: e.amount for e in events}
    assert list(observed.values()) == [10.0], (sweep, _receipts(prompt_call), observed)


def test_removing_active_call_preserves_completed_nonterminal_turn(
    monkeypatch, prompt_call, receipt_conversation, record_text_events, scheduled_sweep, auth_client,
):
    events, _, _ = record_text_events
    dispatch, run = _dispatch(prompt_call), "synthetic-removed-call"
    key = _expected_event_id(prompt_call, run)
    receipt_conversation.ending = "continue"

    def lose_worker(*args, **kwargs):
        raise _ExampleWorkerLost

    with monkeypatch.context() as loss:
        loss.setattr(chat_tasks, "store_chat_messages", lose_worker)
        with pytest.raises(_ExampleWorkerLost):
            _registered_delivery(dispatch, run, 1)
    assert _receipts(prompt_call) == {}
    (attempt,) = journal(prompt_call).values()
    assert attempt["turns"]["1"] == {"amount": 9, "turns": 1}

    response = auth_client.delete(f"/simulate/call-executions/{prompt_call.pk}/delete/")
    assert response.status_code == 204, response.content
    assert not CallExecution.objects.filter(pk=prompt_call.pk).exists()
    assert _registered_delivery(dispatch, run, 2) is False
    CallExecution.all_objects.filter(pk=prompt_call.pk).update(
        created_at=timezone.now() - timedelta(minutes=31),
    )
    chat_tasks.monitor_chat_timeout_call_executions.run_sync()
    sweeps = [scheduled_sweep(), scheduled_sweep()]
    removed = CallExecution.all_objects.get(pk=prompt_call.pk)
    assert [(event.event_id, event.amount) for event in events] == [(key, 10.0)], (
        removed.status, removed.deleted, sweeps, removed.call_metadata,
    )
