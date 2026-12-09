"""Prompt chat retries preserve stored turns that predate the usage journal."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import transaction

from simulate.models import CallExecution
from simulate.models import TestExecution as SimulationExecution
from simulate.models.chat_message import ChatMessageModel
from simulate.services import chat_sim
from simulate.services.chat_service_manager import ChatServiceManager
from simulate.services.test_executor import (
    PROMPT_CHAT_TURNS_KEY,
    PROMPT_CHAT_USAGE_RUN_KEY,
    PromptChatUsage,
)
from simulate.services.types.chat import ChatProviderChoices, LLMUsage
from simulate.tasks import chat_sim as chat_tasks
from simulate.tests.test_futureagi_chat_service import (  # noqa: F401
    chat_assistant,
    chat_session,
)
from simulate.tests.test_prompt_chat_receipt_recovery import (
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
    rerun_prompt_call,
)

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def pre_journal_transcript(prompt_call, receipt_conversation):
    dispatch = _dispatch(prompt_call)
    run = "example-rollout-retry"
    prompt_call.refresh_from_db()
    session_id = "previous-provider-session"
    prompt_call.call_metadata.update({
        PROMPT_CHAT_USAGE_RUN_KEY: run,
        "chat_session_id": session_id,
    })
    prompt_call.save(update_fields=["call_metadata"])
    run_test = prompt_call.test_execution.run_test
    # A stored opening and one input/output pair, from before journal writes.
    for role, text, tokens in (
        ("user", "example opening", 5),
        ("assistant", "example reply", 3),
        ("user", "example response", 7),
    ):
        ChatMessageModel.objects.create(
            call_execution=prompt_call,
            organization=run_test.organization,
            workspace=run_test.workspace,
            session_id=session_id,
            role=role,
            messages=[text],
            content=[{"role": role, "content": text}],
            tokens=tokens,
        )
    assert PROMPT_CHAT_TURNS_KEY not in prompt_call.call_metadata
    assert _receipts(prompt_call) == {}
    return dispatch, run


@pytest.mark.parametrize("late_failure", [False, True], ids=["before-opening", "after-turn"])
def test_sweep_recovers_turns_stored_before_journal_rollout(
    monkeypatch, prompt_call, pre_journal_transcript, receipt_conversation,
    record_text_events, scheduled_sweep, late_failure,
):
    events, _, _ = record_text_events
    dispatch, run = pre_journal_transcript
    receipt_conversation.ending = "continue"
    store = chat_tasks.store_chat_messages

    def lose_worker_after_storing_journaled_turn(*args, **kwargs):
        assert store(*args, **kwargs) is True
        raise _ExampleWorkerLost

    def lose_worker_before_opening(**kwargs):
        raise _ExampleWorkerLost

    with monkeypatch.context() as loss:
        if late_failure:
            loss.setattr(
                chat_tasks, "store_chat_messages", lose_worker_after_storing_journaled_turn
            )
        else:
            loss.setattr(
                receipt_conversation.provider.create_session,
                "side_effect",
                lose_worker_before_opening,
            )
        with pytest.raises(_ExampleWorkerLost):
            _registered_delivery(dispatch, run, 2)
    assert _receipts(prompt_call) == {}
    assert not events
    CallExecution.objects.filter(pk=prompt_call.pk).update(
        status=CallExecution.CallStatus.CANCELLED
    )
    scheduled_sweep()
    scheduled_sweep()
    amount, turns = (24.0, 3) if late_failure else (15.0, 2)
    assert [(e.event_id, e.amount, e.properties["turns"]) for e in events] == [
        (_expected_event_id(prompt_call, run), amount, turns)
    ]


def test_normal_retry_includes_turns_stored_before_journal_rollout(
    prompt_call, pre_journal_transcript, record_text_events, scheduled_sweep,
):
    events, _, _ = record_text_events
    dispatch, run = pre_journal_transcript
    assert _registered_delivery(dispatch, run, 2) is True
    assert [(e.event_id, e.amount, e.properties["turns"]) for e in events] == [
        (_expected_event_id(prompt_call, run), 24.0, 3)
    ]
    assert _registered_delivery(dispatch, run, 3) is True
    scheduled_sweep()
    assert len(events) == 1


@pytest.fixture
def mixed_transcript(
    auth_client, prompt_call, pre_journal_transcript, chat_session,
    record_text_events, monkeypatch, send_identity,
):
    events, _, _ = record_text_events
    dispatch, run = pre_journal_transcript
    SimulationExecution.objects.filter(pk=prompt_call.test_execution_id).update(
        status=SimulationExecution.ExecutionStatus.RUNNING
    )
    session_id = str(chat_session.pk)
    ChatMessageModel.objects.filter(call_execution=prompt_call).update(
        session_id=session_id
    )
    prompt_call.call_metadata["chat_session_id"] = session_id
    prompt_call.save(update_fields=["call_metadata"])
    deliveries = []
    monkeypatch.setattr(
        chat_tasks.store_chat_messages, "apply_async", lambda **kw: deliveries.append(kw)
    )
    monkeypatch.setattr(chat_tasks, "notify_simulation_update", lambda **kw: None)
    run_test = prompt_call.test_execution.run_test
    manager = ChatServiceManager(
        provider=ChatProviderChoices.FUTUREAGI,
        organization_id=str(run_test.organization_id),
        workspace_id=str(run_test.workspace_id),
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *_: manager)
    monkeypatch.setattr(
        manager.engine,
        "_call_llm",
        lambda **kw: {
            "content": "Example SDK reply",
            "usage": LLMUsage(input_tokens=15, output_tokens=8, total_tokens=23),
        },
    )
    headers = {"Idempotency-Key": str(uuid4())} if send_identity == "keyed" else {}
    response = auth_client.post(
        f"/simulate/call-executions/{prompt_call.pk}/chat/send-message/",
        {"messages": [{"role": "user", "content": "Example SDK request"}]},
        format="json", headers=headers,
    )
    assert response.status_code == 200, response.content
    (job,) = deliveries
    if send_identity == "legacy-queue":
        # Older SDK deliveries requested a receipt flush but did not pass the
        # ID of the committed nonterminal receipt to the storage task.
        job["kwargs"]["prompt_attempt"].pop("receipt_key", None)
    assert chat_tasks.store_chat_messages._original_func(
        *job["args"], **job["kwargs"]
    ) is True
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 5
    assert [(e.amount, e.properties["turns"]) for e in events] == [(23, 1)]
    (sdk_id,) = _receipts(prompt_call)
    assert PROMPT_CHAT_TURNS_KEY not in prompt_call.call_metadata
    return dispatch, run, manager, sdk_id


@pytest.mark.parametrize("send_identity", ["keyed", "cursor", "legacy-queue"])
def test_rollout_retry_excludes_sdk_turn_with_its_own_receipt(
    auth_client, prompt_call, mixed_transcript, record_text_events,
    scheduled_sweep, monkeypatch,
):
    dispatch, run, manager, sdk_id = mixed_transcript
    events, _, _ = record_text_events

    def lose_worker_before_opening(*args, **kwargs):
        raise _ExampleWorkerLost

    monkeypatch.setattr(manager.engine, "create_session", lose_worker_before_opening)
    monkeypatch.setattr(
        "simulate.services.test_executor.check_usage",
        lambda *a: SimpleNamespace(allowed=True),
    )
    with pytest.raises(_ExampleWorkerLost):
        _registered_delivery(dispatch, run, 2)
    cancel = auth_client.post(
        f"/simulate/test-executions/{prompt_call.test_execution_id}/cancel/",
        {},
        format="json",
    )
    assert cancel.status_code == 200, cancel.content
    assert scheduled_sweep()["publish_failures"] == 0
    assert scheduled_sweep()["scanned"] == 0
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED
    assert [(str(e.event_id), e.amount, e.properties["turns"]) for e in events] == [
        (sdk_id, 23, 1), (str(_expected_event_id(prompt_call, run)), 15, 2),
    ]
    assert all(r["state"] == "sent" for r in _receipts(prompt_call).values())


@pytest.mark.parametrize("send_identity", ["keyed", "cursor"])
def test_transcript_fallback_counts_only_turns_without_sdk_receipts(
    prompt_call, mixed_transcript, record_text_events, scheduled_sweep,
):
    _, run, _, sdk_id = mixed_transcript
    events, _, _ = record_text_events
    journal_id = _expected_event_id(prompt_call, run)
    with transaction.atomic():
        locked = CallExecution.objects.select_for_update().get(pk=prompt_call.pk)
        # A terminal delivery without a journal freezes from transcript totals.
        usage = PromptChatUsage.from_call(locked)
        assert usage.freeze_receipt(locked, persist=True) == journal_id
    assert scheduled_sweep()["publish_failures"] == 0
    assert scheduled_sweep()["scanned"] == 0
    assert [(str(e.event_id), e.amount, e.properties["turns"]) for e in events] == [
        (sdk_id, 23, 1), (journal_id, 15, 2),
    ]


@pytest.mark.parametrize("whole_execution", [False, True], ids=["one-call", "whole-execution"])
@pytest.mark.parametrize("sweep_before_rerun", [True, False], ids=["sweep-first", "rerun-first"])
def test_sweep_recovers_cancelled_transcript_without_first_new_delivery(
    auth_client, prompt_call, pre_journal_transcript, record_text_events,
    scheduled_sweep, rerun_prompt_call, sweep_before_rerun, whole_execution,
):
    events, _, _ = record_text_events
    _, run = pre_journal_transcript
    response = auth_client.post(
        f"/simulate/test-executions/{prompt_call.test_execution_id}/cancel/",
        {}, format="json",
    )
    assert response.status_code == 200, response.content
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED

    def observed():
        return [(e.event_id, e.amount, e.properties["turns"]) for e in events]

    wanted = [(_expected_event_id(prompt_call, run), 15.0, 2)]
    scans = []
    if sweep_before_rerun:
        scans.extend([scheduled_sweep(), scheduled_sweep()])
        assert observed() == wanted, (scans, _receipts(prompt_call))
    next_dispatch = rerun_prompt_call(whole_execution=whole_execution)
    assert not ChatMessageModel.objects.filter(call_execution=prompt_call).exists()
    scans.extend([scheduled_sweep(), scheduled_sweep()])
    assert observed() == wanted, (scans, _receipts(prompt_call))

    next_run = "example-rollout-rerun"
    assert _registered_delivery(next_dispatch, next_run, 1) is True
    scheduled_sweep()
    assert observed() == [*wanted, (_expected_event_id(prompt_call, next_run), 10.0, 2)]
