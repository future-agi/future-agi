"""SDK sends settle their own prompt chat usage within a retry window."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from structlog.testing import capture_logs

from simulate.models import CallExecution
from simulate.models import TestExecution as SimulationExecution
from simulate.models.chat_message import ChatMessageModel
from simulate.models.chat_simulator import SDKPromptChatSend
from simulate.pydantic_schemas.chat import ChatMessage, ChatRole
from simulate.services import chat_sim
from simulate.services.chat_service_manager import ChatServiceManager
from simulate.services.test_executor import (
    PROMPT_CHAT_CLAIM_KEY,
    PROMPT_CHAT_RECEIPTS_KEY,
    PROMPT_CHAT_TERMINAL_KEY,
    PROMPT_CHAT_USAGE_RUN_KEY,
    PromptChatUsage,
    flush_prompt_chat_receipts,
)
from simulate.services.types.chat import ChatProviderChoices, LLMUsage
from simulate.services.vapi_chat import service as vapi
from simulate.tasks import chat_sim as chat_tasks
from simulate.tasks.prompt_chat_usage import flush_pending_prompt_chat_usage
from simulate.tests.test_futureagi_chat_service import (  # noqa: F401
    chat_assistant,
    chat_session,
)
from simulate.tests.test_prompt_chat_usage import (  # noqa: F401
    prompt_call,
    record_text_events,
)

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]


@pytest.fixture
def sdk_send(auth_client, prompt_call, monkeypatch, django_capture_on_commit_callbacks):
    execution = prompt_call.test_execution
    execution.status = SimulationExecution.ExecutionStatus.RUNNING
    execution.save(update_fields=["status"])
    prompt_call.call_metadata = {
        PROMPT_CHAT_CLAIM_KEY: "example-claim",
        PROMPT_CHAT_USAGE_RUN_KEY: "example-run",
        "chat_session_id": "example-session",
    }
    prompt_call.save(update_fields=["call_metadata"])

    def respond(*, session_id, messages):
        assert session_id == "example-session"
        return SimpleNamespace(
            success=True,
            input_messages=messages,
            output_messages=[
                ChatMessage(role=ChatRole.ASSISTANT, content="Example reply")
            ],
            usage=SimpleNamespace(input_tokens=11, output_tokens=6, total_tokens=17),
            has_chat_ended=False,
            ended_reason=None,
        )

    provider = SimpleNamespace(
        get_session=lambda session: SimpleNamespace(success=True, messages=[]),
        send_message=Mock(side_effect=respond),
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: provider)
    monkeypatch.setattr(chat_tasks.store_chat_messages, "apply_async", Mock())

    def send(content="Example message", *, send_key=None, **fields):
        headers = {"Idempotency-Key": str(send_key)} if send_key else {}
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(
                f"/simulate/call-executions/{prompt_call.id}/chat/send-message/",
                {"messages": [{"role": "user", "content": content}], **fields},
                format="json",
                headers=headers,
            )

    return send, provider


def test_sdk_send_on_ongoing_prompt_run_records_one_event(
    sdk_send, prompt_call, record_text_events
):
    send, _ = sdk_send
    events, _, _ = record_text_events

    response = send(metrics={"latency": 42})

    assert response.status_code == 200
    assert len(events) == 1
    (event,) = events
    assert event.amount == 17
    assert event.properties == {
        "source": "simulate",
        "source_id": str(prompt_call.id),
        "turns": 1,
        "total_tokens": 17,
    }


def test_sdk_send_retry_keeps_one_accepted_event(sdk_send, record_text_events):
    send, provider = sdk_send
    events, _, _ = record_text_events

    assert send().status_code == 200
    assert send().status_code == 200

    assert provider.send_message.call_count == 2
    assert len({event.event_id for event in events}) == 1


def test_sdk_send_with_different_messages_gets_another_event_id(
    sdk_send, record_text_events
):
    send, _ = sdk_send
    events, _, _ = record_text_events

    assert send("Example first message").status_code == 200
    assert send("Example next message").status_code == 200

    assert len({event.event_id for event in events}) == 2


def test_sdk_send_leaves_pending_receipt_when_publishing_fails(
    sdk_send, prompt_call, record_text_events, monkeypatch
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    attempted = set()

    def fail(event):
        prompt_call.refresh_from_db()
        receipt = prompt_call.call_metadata.get(PROMPT_CHAT_RECEIPTS_KEY, {})[
            str(event.event_id)
        ]
        assert receipt["state"] == "pending"
        attempted.add(event.event_id)
        raise RuntimeError("Example publisher outage")

    with monkeypatch.context() as outage, capture_logs() as logs:
        outage.setattr("ee.usage.services.emitter.emit", fail)
        assert send().status_code == 200

    assert len(attempted) == 1
    (event_id,) = attempted
    prompt_call.refresh_from_db()
    assert prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][str(event_id)] == {
        "run": "example-run",
        "amount": 17,
        "turns": 1,
        "state": "pending",
    }
    assert any(log.get("reason") == "publish_failed" for log in logs)

    assert send().status_code == 200
    assert [event.event_id for event in events] == [event_id]
    prompt_call.refresh_from_db()
    receipt = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][str(event_id)]
    assert receipt["state"] == "sent"


def test_sdk_send_reuses_receipt_with_unavailable_cache(
    sdk_send, record_text_events, monkeypatch
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    add = cache.add

    def fail(key, *args, **kwargs):
        if key.startswith("prompt-chat-send:"):
            raise RuntimeError("Example cache outage")
        return add(key, *args, **kwargs)

    monkeypatch.setattr(cache, "add", fail)
    assert send().status_code == 200
    assert send().status_code == 200

    assert len({event.event_id for event in events}) == 1


def test_sdk_send_refused_by_new_claim_records_no_event(
    sdk_send, prompt_call, record_text_events
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    respond = provider.send_message.side_effect

    def supersede(**kwargs):
        CallExecution.objects.filter(pk=prompt_call.pk).update(
            call_metadata={
                **prompt_call.call_metadata,
                PROMPT_CHAT_CLAIM_KEY: "example-new-claim",
            }
        )
        return respond(**kwargs)

    provider.send_message.side_effect = supersede
    assert send().status_code == 400
    assert events == []
    prompt_call.refresh_from_db()
    assert PROMPT_CHAT_RECEIPTS_KEY not in prompt_call.call_metadata


def test_sdk_terminal_send_hands_off_its_own_event(
    sdk_send, prompt_call, record_text_events, monkeypatch
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    assert send().status_code == 200
    respond = provider.send_message.side_effect

    def terminal(**kwargs):
        response = respond(**kwargs)
        response.has_chat_ended = True
        return response

    provider.send_message.side_effect = terminal
    monkeypatch.setattr(chat_sim, "notify_simulation_update", Mock())
    assert send("Example final message").status_code == 200

    assert [event.amount for event in events] == [17, 17]
    prompt_call.refresh_from_db()
    terminal_key = prompt_call.call_metadata[PROMPT_CHAT_TERMINAL_KEY]["receipt"]
    assert terminal_key == str(events[-1].event_id)
    delivery = chat_tasks.store_chat_messages.apply_async.call_args.kwargs
    assert delivery["kwargs"]["prompt_attempt"]["receipt_key"] == terminal_key

    monkeypatch.setattr(chat_tasks, "notify_simulation_update", Mock())
    monkeypatch.setattr(chat_tasks, "_aggregate_chat_metrics", Mock())
    monkeypatch.setattr(chat_tasks, "_dispatch_chat_completion", Mock())
    assert chat_tasks.store_chat_messages._original_func(
        *delivery["args"], **delivery["kwargs"]
    ) is True
    assert len(events) == 2


def _run_delivery(delivery):
    payload = delivery.kwargs
    return chat_tasks.store_chat_messages._original_func(
        *payload["args"], **payload["kwargs"]
    )


def _mute_storage_side_effects(monkeypatch):
    monkeypatch.setattr(chat_sim, "notify_simulation_update", Mock())
    monkeypatch.setattr(chat_tasks, "notify_simulation_update", Mock())
    monkeypatch.setattr(chat_tasks, "_aggregate_chat_metrics", Mock())
    monkeypatch.setattr(chat_tasks, "_dispatch_chat_completion", Mock())


def test_swallowed_stream_failure_must_not_acknowledge_receipt(
    sdk_send, prompt_call, record_text_events, monkeypatch
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    swallowed_failure = Mock(return_value=None)
    with monkeypatch.context() as outage:
        outage.setattr("ee.usage.services.emitter.emit", swallowed_failure)
        assert send().status_code == 200
    prompt_call.refresh_from_db()
    (key,) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    before = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][key]["state"]
    assert swallowed_failure.call_count >= 1
    flush_prompt_chat_receipts(prompt_call)
    assert (before, [str(e.event_id) for e in events]) == ("pending", [key])


def test_next_send_and_terminal_storage_replay_older_receipt(
    sdk_send,
    prompt_call,
    record_text_events,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    _mute_storage_side_effects(monkeypatch)
    with monkeypatch.context() as outage:
        outage.setattr(
            "ee.usage.services.emitter.emit", Mock(side_effect=OSError("Offline"))
        )
        assert send("Example first turn").status_code == 200
    prompt_call.refresh_from_db()
    (first,) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    assert prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][first]["state"] == "pending"
    queue = chat_tasks.store_chat_messages.apply_async
    with django_capture_on_commit_callbacks(execute=True):
        assert _run_delivery(queue.call_args) is True
    assert [str(event.event_id) for event in events] == [first]

    respond = provider.send_message.side_effect

    def terminal(**kwargs):
        response = respond(**kwargs)
        response.has_chat_ended = True
        return response

    provider.send_message.side_effect = terminal
    assert send("Example different final turn").status_code == 200
    assert _run_delivery(queue.call_args) is True
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    ledger = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    assert (ledger[first]["state"], len({str(event.event_id) for event in events})) == (
        "sent",
        2,
    )


def test_repeated_text_after_an_intervening_turn_is_new_usage(
    sdk_send,
    prompt_call,
    record_text_events,
    chat_session,
    organization,
    workspace,
    monkeypatch,
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    prompt_call.call_metadata["chat_session_id"] = str(chat_session.pk)
    prompt_call.save(update_fields=["call_metadata"])
    manager = ChatServiceManager(
        provider=ChatProviderChoices.FUTUREAGI,
        organization_id=str(organization.pk), workspace_id=str(workspace.pk),
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: manager)
    context_sizes = []
    model_counts = iter((11, 21, 31))

    def model(**kwargs):
        context_sizes.append(len(kwargs["messages"]))
        n = next(model_counts)
        return {
            "content": f"Example reply {n}",
            "usage": LLMUsage(input_tokens=n, output_tokens=3, total_tokens=n + 3),
        }

    monkeypatch.setattr(manager.engine, "_call_llm", model)
    monkeypatch.setattr(chat_tasks, "notify_simulation_update", Mock())

    for text in ("Please check again", "Use the updated example", "Please check again"):
        assert send(text).status_code == 200
        assert _run_delivery(chat_tasks.store_chat_messages.apply_async.call_args) is True
    assert context_sizes == [2, 4, 6]
    chat_session.refresh_from_db()
    assert chat_session.total_tokens == 72
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 6
    assert ([e.amount for e in events], len({e.event_id for e in events})) == (
        [14, 24, 34],
        3,
    )


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "example-prompt-chat-retry-eviction",
        }
    }
)
def test_retry_after_nonce_eviction_during_publish_outage(
    sdk_send, prompt_call, record_text_events, monkeypatch
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    with monkeypatch.context() as outage:
        outage.setattr(
            "ee.usage.services.emitter.emit", Mock(side_effect=OSError("Offline"))
        )
        assert send().status_code == 200
    prompt_call.refresh_from_db()
    (original,) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    cache.clear()  # Evicts even the legacy retry nonce, without touching shared caches.
    assert send().status_code == 200
    flush_prompt_chat_receipts(prompt_call)
    assert (len({e.event_id for e in events}), str(events[-1].event_id)) == (1, original)


@pytest.mark.django_db(transaction=True)
def test_inflight_retry_reuses_receipt_when_another_send_finishes_first(
    sdk_send, prompt_call, record_text_events, organization, workspace
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    a = "Example turn A"
    b = "Example turn B"
    assert send(a).status_code == 200  # A was accepted; model loss of its HTTP reply.
    original_id = str(events[0].event_id)
    entered, release = Event(), Event()
    respond = provider.send_message.side_effect

    def delay_retry(**kwargs):
        if kwargs["messages"][0].content == a:
            entered.set()
            assert release.wait(timeout=15)
        return respond(**kwargs)

    def retry_a():
        try:
            return chat_sim.send_message_to_chat(
                CallExecution.objects.get(pk=prompt_call.pk),
                organization,
                workspace,
                [ChatMessage(role=ChatRole.USER, content=a)],
            )
        finally:
            connections.close_all()

    provider.send_message.side_effect = delay_retry
    with ThreadPoolExecutor(max_workers=1) as pool:
        retry = pool.submit(retry_a)
        try:
            assert entered.wait(timeout=15)
            assert send(b).status_code == 200
            assert len(events) == 2
            other_id = str(events[1].event_id)
        finally:
            release.set()
        assert retry.result(timeout=15) is not None

    prompt_call.refresh_from_db()
    expected_ids = {original_id, other_id}
    assert (
        {str(e.event_id) for e in events},
        set(prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]),
    ) == (expected_ids, expected_ids)


def test_independent_adjacent_turns_with_same_text_each_record_usage(
    sdk_send,
    prompt_call,
    record_text_events,
    chat_session,
    organization,
    workspace,
    monkeypatch,
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    prompt_call.call_metadata["chat_session_id"] = str(chat_session.pk)
    prompt_call.save(update_fields=["call_metadata"])
    manager = ChatServiceManager(
        provider=ChatProviderChoices.FUTUREAGI,
        organization_id=str(organization.pk),
        workspace_id=str(workspace.pk),
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: manager)
    monkeypatch.setattr(chat_tasks, "notify_simulation_update", Mock())
    context_sizes = []

    def model(**kwargs):
        context_sizes.append(len(kwargs["messages"]))
        n = 11 if len(context_sizes) == 1 else 21
        return {
            "content": f"Example reply {n}",
            "usage": LLMUsage(input_tokens=n, output_tokens=3, total_tokens=n + 3),
        }

    monkeypatch.setattr(manager.engine, "_call_llm", model)
    for latency in (10, 20):
        # Each reply is received and stored before the next POST.
        response = send("Please check again", metrics={"latency": latency})
        assert response.status_code == 200
        assert _run_delivery(chat_tasks.store_chat_messages.apply_async.call_args) is True
    assert context_sizes == [2, 4]
    chat_session.refresh_from_db()
    assert chat_session.total_tokens == 38
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 4
    assert ([e.amount for e in events], len({e.event_id for e in events})) == ([14, 24], 2)


def test_unrelated_stream_entry_referencing_receipt_is_not_acknowledgement(
    sdk_send, prompt_call, record_text_events, prompt_chat_usage_stream, monkeypatch
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    unrelated_id = str(uuid4())

    def swallow_target_but_publish_unrelated(event):
        unrelated = event.model_copy(
            update={
                "event_id": unrelated_id,
                "properties": {
                    **event.properties,
                    "related_event_id": str(event.event_id),
                },
            }
        )
        prompt_chat_usage_stream.acknowledge(unrelated)

    with monkeypatch.context() as outage:
        outage.setattr("ee.usage.services.emitter.emit", swallow_target_but_publish_unrelated)
        assert send().status_code == 200
    prompt_call.refresh_from_db()
    (receipt_id,) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    before = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][receipt_id]["state"]
    assert set(prompt_chat_usage_stream.event_ids()) == {unrelated_id}
    flush_prompt_chat_receipts(prompt_call)
    assert (before, [str(e.event_id) for e in events]) == ("pending", [receipt_id])


def test_fenced_nonterminal_storage_replays_already_accepted_receipt(
    sdk_send,
    prompt_call,
    record_text_events,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    with monkeypatch.context() as outage:
        outage.setattr("ee.usage.services.emitter.emit", Mock(return_value=None))
        assert send("Example accepted before outage recovery").status_code == 200
        first_delivery = chat_tasks.store_chat_messages.apply_async.call_args
        provider.send_message.side_effect = OSError("Synthetic provider failure")
        assert send("Example failed next turn").status_code == 500

    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.FAILED
    (receipt_id,) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    assert prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][receipt_id]["state"] == "pending"
    # A fenced delivery must not write rows, but can replay independently accepted work.
    with django_capture_on_commit_callbacks(execute=True):
        assert _run_delivery(first_delivery) is False
    assert send("Example later attempt").status_code == 400
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 0
    prompt_call.refresh_from_db()
    assert (
        [str(e.event_id) for e in events],
        prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][receipt_id]["state"],
    ) == ([receipt_id], "sent")


def test_terminal_sdk_receipt_settles_separately_from_prompt_journal(
    sdk_send, prompt_call, record_text_events, monkeypatch
):
    send, provider = sdk_send
    events, _, legacy_recorder = record_text_events
    _mute_storage_side_effects(monkeypatch)
    PromptChatUsage.from_call(prompt_call).record_turn(prompt_call, 0, 7, complete=True)
    respond = provider.send_message.side_effect

    def terminal(**kwargs):
        response = respond(**kwargs)
        response.has_chat_ended = True
        return response

    provider.send_message.side_effect = terminal
    with monkeypatch.context() as outage:
        outage.setattr("ee.usage.services.emitter.emit", Mock(return_value=None))
        assert send("Example terminal message").status_code == 200

    # No delivery: the sweep settles both the pending SDK receipt and the
    # completed prompt turn, which still belongs to the dispatch journal.
    assert flush_pending_prompt_chat_usage._original_func()["publish_failures"] == 0
    assert sorted((e.amount, e.properties["turns"]) for e in events) == [(7, 1), (17, 1)]
    assert len({e.event_id for e in events}) == 2

    assert _run_delivery(chat_tasks.store_chat_messages.apply_async.call_args) is True
    legacy_recorder.assert_called_once()
    assert legacy_recorder.call_args.kwargs["config"]["total_tokens"] == 17
    assert len(events) == 2


def test_sdk_send_key_replays_original_after_another_send(
    sdk_send, record_text_events
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    first_key = uuid4()

    first = send("First example", send_key=first_key)
    assert first.status_code == 200
    assert send("Second example", send_key=uuid4()).status_code == 200
    original_ids = [e.event_id for e in events]
    assert len(set(original_ids)) == 2

    retry = send("First example", send_key=first_key)
    assert retry.status_code == 200
    assert [e.event_id for e in events] == original_ids
    assert retry.json() == first.json()
    assert provider.send_message.call_count == 2


def test_sdk_distinct_send_keys_record_identical_payloads_separately(
    sdk_send, record_text_events
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    first, second = uuid4(), uuid4()
    payload = {"metrics": {"latency": 42}}

    assert send(send_key=first, **payload).status_code == 200
    assert send(send_key=second, **payload).status_code == 200
    assert len({e.event_id for e in events}) == 2
    assert [e.amount for e in events] == [17, 17]

    assert send(send_key=first, **payload).status_code == 200
    assert len(events) == 2
    assert provider.send_message.call_count == 2


def test_sdk_send_key_cannot_replay_a_changed_payload(sdk_send, record_text_events):
    send, provider = sdk_send
    events, _, _ = record_text_events
    key = uuid4()

    assert send("Original example", send_key=key).status_code == 200
    assert send("Changed example", send_key=key).status_code == 400
    assert provider.send_message.call_count == len(events) == 1


def test_sdk_retry_replays_terminal_response_after_execution_completes(
    sdk_send, prompt_call, record_text_events, monkeypatch
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    _mute_storage_side_effects(monkeypatch)
    respond = provider.send_message.side_effect

    def terminal(**kwargs):
        result = respond(**kwargs)
        result.has_chat_ended = True
        return result

    provider.send_message.side_effect = terminal
    key = uuid4()
    first = send(send_key=key)
    assert first.status_code == 200
    assert _run_delivery(chat_tasks.store_chat_messages.apply_async.call_args) is True
    SimulationExecution.objects.filter(pk=prompt_call.test_execution_id).update(
        status=SimulationExecution.ExecutionStatus.COMPLETED
    )

    retry = send(send_key=key)
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert send(send_key=uuid4()).status_code == 400
    assert provider.send_message.call_count == len(events) == 1


def test_sdk_nonterminal_storage_during_outage_is_replayed_by_sweep(
    sdk_send,
    prompt_call,
    record_text_events,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    _mute_storage_side_effects(monkeypatch)

    with monkeypatch.context() as outage:
        outage.setattr("ee.usage.services.emitter.emit", Mock(return_value=None))
        assert send().status_code == 200
        with django_capture_on_commit_callbacks(execute=True):
            assert _run_delivery(chat_tasks.store_chat_messages.apply_async.call_args) is True

    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 2
    assert events == []
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.ONGOING
    (key,) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    assert prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][key]["state"] == "pending"

    assert flush_pending_prompt_chat_usage._original_func()["publish_failures"] == 0
    assert [str(e.event_id) for e in events] == [key]
    prompt_call.refresh_from_db()
    assert prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][key]["state"] == "sent"


class SimulatedWorkerLoss(BaseException):
    pass


def test_sdk_remote_send_reports_unknown_without_resending_after_lease_ends(
    sdk_send, prompt_call, record_text_events, monkeypatch
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    _mute_storage_side_effects(monkeypatch)
    provider.get_session = Mock(wraps=provider.get_session)
    key = uuid4()

    def lose_worker(*args, **kwargs):
        assert provider.send_message.call_count == 1
        raise SimulatedWorkerLoss

    with monkeypatch.context() as crash:
        crash.setattr(chat_sim, "_commit_sdk_prompt_outcome", lose_worker)
        with pytest.raises(SimulatedWorkerLoss):
            send(send_key=key)

    unknown_send = SDKPromptChatSend.objects.get(call_execution=prompt_call)
    assert unknown_send.response is None
    assert events == []
    pending = send(send_key=key)
    assert pending.status_code == 400
    assert "still in progress" in pending.json()["message"]
    assert provider.send_message.call_count == 1
    assert provider.get_session.call_count == 1

    unknown_send.lease_expires_at = timezone.now() - timedelta(seconds=1)
    unknown_send.save(update_fields=["lease_expires_at"])
    retry = send(send_key=key)
    assert provider.send_message.call_count == 1, "An expired remote send was repeated"
    assert provider.get_session.call_count == 1
    assert retry.status_code == 409
    assert retry.json()["code"] == "send_outcome_unknown"
    assert "check the transcript" in retry.json()["message"].lower()
    assert "new Idempotency-Key" in retry.json()["message"]
    assert send(send_key=key).json() == retry.json()
    assert events == []

    # After checking the transcript, the client can continue with a new key.
    # The new send can also complete the call without waiting on the old row.
    respond = provider.send_message.side_effect

    def terminal(**kwargs):
        result = respond(**kwargs)
        result.has_chat_ended = True
        return result

    provider.send_message.side_effect = terminal
    with monkeypatch.context() as outage:
        outage.setattr("ee.usage.services.emitter.emit", Mock(return_value=None))
        assert send("Next example message", send_key=uuid4()).status_code == 200
    assert provider.send_message.call_count == 2
    assert events == []
    assert flush_pending_prompt_chat_usage._original_func()["publish_failures"] == 0
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    (receipt_id,) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY]
    assert [(str(e.event_id), e.amount) for e in events] == [(receipt_id, 17)]
    assert receipt_id != str(unknown_send.pk)
    assert send(send_key=key).json() == retry.json()
    assert provider.send_message.call_count == 2
    assert provider.get_session.call_count == 2
    assert SDKPromptChatSend.objects.filter(
        pk=unknown_send.pk,
        response__isnull=True,
        lease_expires_at=unknown_send.lease_expires_at,
    ).exists()


def test_sdk_native_send_can_retry_after_lease_ends(
    sdk_send,
    prompt_call,
    record_text_events,
    chat_session,
    organization,
    workspace,
    monkeypatch,
):
    send, _ = sdk_send
    events, _, _ = record_text_events
    prompt_call.call_metadata["chat_session_id"] = str(chat_session.pk)
    prompt_call.save(update_fields=["call_metadata"])
    manager = ChatServiceManager(
        provider=ChatProviderChoices.FUTUREAGI,
        organization_id=str(organization.pk),
        workspace_id=str(workspace.pk),
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: manager)
    llm = Mock(
        return_value={
            "content": "Example native reply",
            "usage": LLMUsage(input_tokens=11, output_tokens=6, total_tokens=17),
        }
    )
    monkeypatch.setattr(manager.engine, "_call_llm", llm)
    initial_messages = list(chat_session.messages)
    key = uuid4()
    with monkeypatch.context() as crash:
        crash.setattr(
            chat_sim, "_commit_sdk_prompt_outcome", Mock(side_effect=SimulatedWorkerLoss)
        )
        with pytest.raises(SimulatedWorkerLoss):
            send(send_key=key)

    chat_session.refresh_from_db()
    assert chat_session.messages == initial_messages
    assert chat_session.total_tokens == 0
    assert events == []
    send_row = SDKPromptChatSend.objects.get(call_execution=prompt_call)
    assert send_row.response is None
    expired = timezone.now() - timedelta(seconds=1)
    SDKPromptChatSend.objects.filter(pk=send_row.pk).update(lease_expires_at=expired)

    response = send(send_key=key)
    assert response.status_code == 200
    assert send(send_key=key).json() == response.json()
    assert llm.call_count == 2
    send_row.refresh_from_db()
    assert send_row.response is not None
    assert send_row.lease_expires_at > expired
    chat_session.refresh_from_db()
    assert len(chat_session.messages) == len(initial_messages) + 2
    assert chat_session.total_tokens == 17
    assert [(str(e.event_id), e.amount) for e in events] == [(str(send_row.pk), 17)]


def test_sdk_terminal_provider_outcome_commits_with_receipt(
    sdk_send,
    prompt_call,
    record_text_events,
    chat_session,
    organization,
    workspace,
    monkeypatch,
):
    prompt_call.call_metadata["chat_session_id"] = str(chat_session.pk)
    prompt_call.save(update_fields=["call_metadata"])
    manager = ChatServiceManager(
        provider=ChatProviderChoices.FUTUREAGI,
        organization_id=str(organization.pk), workspace_id=str(workspace.pk),
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: manager)
    monkeypatch.setattr(
        manager.engine,
        "_call_llm",
        lambda **kwargs: {
            "content": "Example terminal reply",
            "usage": LLMUsage(input_tokens=11, output_tokens=6, total_tokens=17),
            "has_chat_ended": True,
            "ended_reason": "Example end",
        },
    )
    send_message = manager.engine.send_message

    def lose_worker_after_provider_commit(*args, **kwargs):
        assert send_message(*args, **kwargs).success
        raise SimulatedWorkerLoss

    monkeypatch.setattr(manager.engine, "send_message", lose_worker_after_provider_commit)
    with pytest.raises(SimulatedWorkerLoss):
        chat_sim.send_message_to_chat(
            prompt_call,
            organization,
            workspace,
            [ChatMessage(role=ChatRole.USER, content="Example request")],
        )

    chat_session.refresh_from_db()
    assert chat_session.has_chat_ended
    assert chat_session.total_tokens == 17
    prompt_call.refresh_from_db()
    receipts = prompt_call.call_metadata.get(PROMPT_CHAT_RECEIPTS_KEY, {})
    assert [(r["amount"], r["state"]) for r in receipts.values()] == [(17, "pending")]
    assert prompt_call.call_metadata[PROMPT_CHAT_TERMINAL_KEY]["receipt"] in receipts
    assert not chat_tasks.store_chat_messages.apply_async.called


@pytest.mark.parametrize("handoff", ["keyed", "unkeyed", "cursor"])
@pytest.mark.parametrize("receipt_published", [False, True], ids=["pending", "sent"])
def test_sdk_sweep_resumes_terminal_handoff_without_delivery(
    sdk_send, prompt_call, record_text_events, monkeypatch, receipt_published, handoff
):
    send, provider = sdk_send
    events, _, _ = record_text_events
    _mute_storage_side_effects(monkeypatch)
    respond = provider.send_message.side_effect

    def terminal(**kwargs):
        result = respond(**kwargs)
        result.has_chat_ended = True
        return result

    provider.send_message.side_effect = terminal
    monkeypatch.setattr(
        chat_tasks.store_chat_messages.apply_async,
        "side_effect",
        SimulatedWorkerLoss,
    )
    # The test's outer transaction does not execute the on-commit callbacks.
    # Kill the request at queue submission, leaving both handoffs unexecuted.
    run = prompt_call.test_execution.run_test
    with pytest.raises(SimulatedWorkerLoss):
        chat_sim.send_message_to_chat(
            prompt_call, run.organization, run.workspace,
            [ChatMessage(role=ChatRole.USER, content="Example terminal request")],
            sdk_send_key=uuid4() if handoff == "keyed" else None,
        )
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.ANALYZING
    terminal_payload = prompt_call.call_metadata[PROMPT_CHAT_TERMINAL_KEY]
    key = terminal_payload["receipt"]
    if handoff == "cursor":
        # A handoff from an older producer identifies its SDK receipt by cursor.
        terminal_payload.pop("sdk")
        prompt_call.save(update_fields=["call_metadata"])
    assert events == []
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 0
    if receipt_published:
        flush_prompt_chat_receipts(prompt_call)
    assert flush_pending_prompt_chat_usage._original_func()["publish_failures"] == 0
    assert [str(e.event_id) for e in events] == [key]
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 2
    assert prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY][key]["state"] == "sent"
    assert PROMPT_CHAT_TERMINAL_KEY not in prompt_call.call_metadata
    assert PromptChatUsage.from_call(prompt_call).totals(prompt_call) == (0, 0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "recovery, keyed",
    [("sweep", True), ("retry", True), ("sweep", False)],
    ids=["sweep", "retry", "without-key"],
)
def test_sdk_remote_terminal_result_remains_owed_after_api_cancel(
    auth_client, prompt_call, record_text_events, monkeypatch, recovery, keyed
):
    events, _, _ = record_text_events
    SimulationExecution.objects.filter(pk=prompt_call.test_execution_id).update(
        status=SimulationExecution.ExecutionStatus.RUNNING
    )
    prompt_call.call_metadata = {
        PROMPT_CHAT_CLAIM_KEY: "example-live-claim",
        PROMPT_CHAT_USAGE_RUN_KEY: "example-live-run",
        "chat_session_id": "example-remote-session",
    }
    prompt_call.save(update_fields=["call_metadata"])
    committed = []

    class RemoteTransport:
        def __init__(self, **kwargs):
            pass

        def get_chat_session(self, session):
            return SimpleNamespace(
                id=session,
                name="Example",
                status="active",
                assistant_id="example",
                messages=[],
            )

        def send_message_to_chat(self, *, chat_session_id, messages):
            committed.append(chat_session_id)
            cancel = auth_client.post(
                f"/simulate/test-executions/{prompt_call.test_execution_id}/cancel/",
                {}, format="json",
            )
            assert cancel.status_code == 200, cancel.content
            prompt_call.refresh_from_db()
            assert prompt_call.status == CallExecution.CallStatus.CANCELLED
            return SimpleNamespace(
                input=messages,
                output=[ChatMessage(role=ChatRole.USER, content="a a a a a a")],
                id="example-provider-message", has_chat_ended=True, costs=[],
            )

    monkeypatch.setattr(vapi, "VapiService", RemoteTransport)
    manager = ChatServiceManager(provider=ChatProviderChoices.VAPI)
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *_: manager)
    storage_dispatch = Mock()
    monkeypatch.setattr(chat_tasks.store_chat_messages, "apply_async", storage_dispatch)
    url = f"/simulate/call-executions/{prompt_call.pk}/chat/send-message/"
    payload = {"messages": [{"role": "user", "content": "a a a"}]}
    headers = {"Idempotency-Key": str(uuid4())} if keyed else {}

    def send():
        response = auth_client.post(url, payload, format="json", headers=headers)
        assert response.status_code == 400, response.content

    with monkeypatch.context() as outage:
        outage.setattr("ee.usage.services.emitter.emit", Mock(return_value=None))
        send()
    assert committed == ["example-remote-session"]
    assert events == []

    sweep = flush_pending_prompt_chat_usage._original_func
    if recovery == "sweep":
        assert sweep()["publish_failures"] == 0
    else:
        send()
    assert [(e.amount, e.properties["turns"]) for e in events] == [(9, 1)]

    send()
    assert sweep()["scanned"] == 0
    assert committed == ["example-remote-session"]
    assert len(events) == 1
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED
    assert PROMPT_CHAT_TERMINAL_KEY not in prompt_call.call_metadata
    storage_dispatch.assert_not_called()
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 0
    ((receipt_key, receipt),) = prompt_call.call_metadata[PROMPT_CHAT_RECEIPTS_KEY].items()
    assert receipt_key == str(events[0].event_id)
    assert receipt["state"] == "sent"
    assert receipt["run"] == "example-live-run"
