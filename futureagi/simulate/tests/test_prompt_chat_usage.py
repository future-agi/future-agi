"""Prompt chats settle text usage once per dispatched call attempt."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import count
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import connection, connections
from django.db.models import Sum
from django.utils import timezone
from temporalio.testing import ActivityEnvironment

from evaluations.usage_step import step_event_id
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import CallExecution, RunTest, Scenarios
from simulate.models.chat_message import ChatMessageModel
from simulate.models.test_execution import TestExecution as SimulationExecution
from simulate.pydantic_schemas.chat import ChatMessage, ChatRole
from simulate.services import chat_sim
from simulate.services.test_executor import PROMPT_CHAT_TURNS_KEY
from simulate.services.test_executor import TestExecutor as SimulationExecutor
from simulate.tasks import chat_sim as chat_tasks

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]


@pytest.fixture
def prompt_call(organization, workspace):
    run = RunTest.objects.create(
        name="Example prompt chat",
        source_type=RunTest.SourceTypes.PROMPT,
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Example prompt scenario", organization=organization, workspace=workspace
    )
    execution = SimulationExecution.objects.create(run_test=run)
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={},
    )


@pytest.fixture
def record_text_events(monkeypatch, prompt_chat_usage_stream):
    from ee.usage.schemas.event_types import BillingEventType
    from ee.usage.schemas.events import UsageEvent

    events = []
    build_event = Mock(wraps=UsageEvent)

    def record(event):
        if event.event_type == BillingEventType.TEXT_CALL:
            events.append(event)
            prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr("ee.usage.services.emitter.emit", record)
    monkeypatch.setattr("ee.usage.schemas.events.UsageEvent", build_event)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *args: SimpleNamespace(allowed=True),
    )
    legacy_recorder = Mock()
    monkeypatch.setattr(
        "simulate.services.test_executor.deduct_cost_for_request", legacy_recorder
    )
    return events, build_event, legacy_recorder


@pytest.fixture
def conversation(monkeypatch):
    # Each initiation makes a new provider session, even on an activity retry.
    session_numbers = count(1)
    real_start = chat_sim.initiate_chat

    def start(call, organization, workspace, *, prompt_usage=None):
        if config.real_start:
            return real_start(call, organization, workspace, prompt_usage=prompt_usage)
        session = f"example-session-{next(session_numbers)}"
        call.call_metadata["chat_session_id"] = session
        call.save(update_fields=["call_metadata"])
        if prompt_usage is not None:
            prompt_usage.record_turn(call, 0, 7, complete=True)
        ChatMessageModel.objects.create(
            call_execution=call,
            role="user",
            content=[{"role": "user", "content": "Hello"}],
            messages=["Hello"],
            tokens=7,
            session_id=session,
            created_at=timezone.now(),
            organization=organization,
            workspace=workspace,
        )
        return [ChatMessage(role=ChatRole.USER, content="Hello")]

    monkeypatch.setattr(chat_sim, "initiate_chat", start)
    # The nested task is run synchronously inside this test's DB transaction.
    monkeypatch.setattr(
        "tfc.temporal.drop_in.decorator.close_old_connections", lambda: None
    )
    monkeypatch.setattr(chat_sim, "notify_simulation_update", Mock())
    monkeypatch.setattr(chat_tasks, "_aggregate_chat_metrics", Mock())
    monkeypatch.setattr("simulate.utils.chat_simulation._aggregate_chat_metrics", Mock())
    monkeypatch.setattr(chat_tasks._run_simulate_evaluations_task, "apply_async", Mock())
    monkeypatch.setattr(
        chat_tasks.monitor_test_execution_for_chat, "apply_async", Mock()
    )

    config = SimpleNamespace(
        ending="simulator",
        real_start=False,
        on_response=lambda: None,
        on_send=lambda: None,
        agent_text="Example answer",
        simulator_text="Example reply",
    )

    def after_store(**kwargs):
        if config.ending == "store-error":
            raise RuntimeError("Example notification error")

    monkeypatch.setattr(chat_tasks, "notify_simulation_update", after_store)

    def respond(history):
        if config.ending == "error":
            raise RuntimeError("Example conversation error")
        content = "" if config.ending == "empty" else config.agent_text
        config.on_response()
        return {"content": content}

    def send(**kwargs):
        config.on_send()
        if config.ending == "stopped":
            CallExecution.objects.filter(pk=config.call_id).update(
                status=CallExecution.CallStatus.CANCELLED
            )
        return SimpleNamespace(
            success=True,
            input_messages=kwargs["messages"],
            output_messages=[
                ChatMessage(role=ChatRole.ASSISTANT, content=config.simulator_text)
            ],
            has_chat_ended=config.ending in {"simulator", "store-error"},
            ended_reason=None,
        )

    monkeypatch.setattr(
        "simulate.services.prompt_based_agent_adapter.create_adapter_from_call_execution",
        lambda *args, **kwargs: SimpleNamespace(generate_response=respond),
    )
    config.provider = SimpleNamespace(
        get_session=lambda session: SimpleNamespace(success=True, messages=[]),
        send_message=send,
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: config.provider)
    return config


def _run(call, workflow_run, attempt=1, *, dispatch=None):
    with (
        patch("temporalio.activity.in_activity", return_value=bool(workflow_run)),
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_run_id=workflow_run, attempt=attempt),
        ),
    ):
        run = chat_tasks.run_single_prompt_chat._original_func
        if dispatch is None:
            return run(str(call.id))
        return run(*dispatch["args"], **dispatch.get("kwargs", {}))


def _dispatch(call):
    CallExecution.objects.filter(pk=call.pk).update(
        status=CallExecution.CallStatus.REGISTERED
    )
    with patch.object(chat_tasks.run_single_prompt_chat, "apply_async") as enqueue:
        assert chat_tasks.process_prompt_based_chat_simulations._original_func() == 1
    enqueue.assert_called_once()
    return enqueue.call_args.kwargs


def _reset_for_another_pass(call):
    # An interrupted attempt can still be ONGOING. A deliberate rerun also
    # reaches ONGOING after the dispatcher claims the same call row again.
    CallExecution.objects.filter(pk=call.pk).update(
        status=CallExecution.CallStatus.ONGOING
    )
    ChatMessageModel.objects.filter(call_execution=call).delete()


def _expected_event_id(call, workflow_run):
    return step_event_id(
        {"evaluated": call.id, "run": workflow_run, "evaluator": "text_call"}
    )


@pytest.mark.parametrize(
    ("ending", "expected_result", "expected_legacy_records"),
    [
        pytest.param("simulator", True, 1, id="simulator"),
        pytest.param("max-turns", True, 1, id="max-turns"),
        pytest.param("empty", True, 1, id="empty"),
        pytest.param("stopped", False, 0, id="stopped"),
        pytest.param("error", False, 0, id="error"),
        pytest.param("store-error", True, 1, id="store-error"),
    ],
)
def test_a_prompt_chat_exit_records_its_text_usage_once(
    prompt_call,
    conversation,
    record_text_events,
    ending,
    expected_result,
    expected_legacy_records,
):
    events, build_event, legacy_recorder = record_text_events
    conversation.ending = ending
    conversation.call_id = prompt_call.id

    assert _run(prompt_call, "example-run-one") is expected_result

    assert len(events) == 1
    (event,) = events
    assert event.amount >= 7
    assert event.amount == ChatMessageModel.objects.filter(
        call_execution=prompt_call
    ).aggregate(total=Sum("tokens"))["total"]
    assert event.properties["source_id"] == str(prompt_call.id)
    assert legacy_recorder.call_count == expected_legacy_records
    assert build_event.call_args.kwargs.get("event_id") == event.event_id
    assert event.event_id == _expected_event_id(prompt_call, "example-run-one")


def test_a_prompt_chat_retry_reuses_its_event_id_but_a_rerun_gets_a_new_one(
    prompt_call, conversation, record_text_events
):
    events, _, _ = record_text_events
    dispatch = _dispatch(prompt_call)
    assert _run(prompt_call, "example-run-one", dispatch=dispatch) is True
    prompt_call.refresh_from_db()
    metadata = prompt_call.call_metadata
    messages = ChatMessageModel.objects.filter(call_execution=prompt_call)
    first_message_ids = set(messages.values_list("id", flat=True))

    assert _run(prompt_call, "example-run-one", 2, dispatch=dispatch) is True
    assert len(events) == 1
    prompt_call.refresh_from_db()
    assert prompt_call.call_metadata == metadata
    assert set(messages.values_list("id", flat=True)) == first_message_ids

    _reset_for_another_pass(prompt_call)
    dispatch = _dispatch(prompt_call)
    assert _run(prompt_call, "example-run-two", dispatch=dispatch) is True
    assert [event.event_id for event in events] == [
        _expected_event_id(prompt_call, "example-run-one"),
        _expected_event_id(prompt_call, "example-run-two"),
    ]


def test_a_second_prompt_chat_finalizer_reuses_the_attempt_event_id(
    prompt_call, conversation, record_text_events
):
    events, _, _ = record_text_events
    assert _run(prompt_call, "example-run-one") is True
    prompt_call.refresh_from_db()

    SimulationExecutor._deduct_call_cost(prompt_call)

    assert len(events) == 2
    assert {event.event_id for event in events} == {
        _expected_event_id(prompt_call, "example-run-one")
    }


def test_a_prompt_chat_without_a_workflow_run_still_records_fresh_usage(
    prompt_call, conversation, record_text_events
):
    events, build_event, _ = record_text_events
    assert _run(prompt_call, "example-run-one") is True
    events.clear()
    build_event.reset_mock()

    # A synchronous rerun must not inherit the previous dispatch's id.
    _reset_for_another_pass(prompt_call)
    assert _run(prompt_call, None) is True
    _reset_for_another_pass(prompt_call)
    assert _run(prompt_call, None) is True

    assert len(events) == 2
    assert len({event.event_id for event in events}) == 2
    assert all("event_id" not in call.kwargs for call in build_event.call_args_list)


def test_a_retry_of_a_finished_dispatch_cannot_take_a_new_claim(
    prompt_call, conversation, record_text_events
):
    events, _, _ = record_text_events
    first = _dispatch(prompt_call)
    assert _run(prompt_call, "example-run-one", dispatch=first) is True
    _reset_for_another_pass(prompt_call)
    second = _dispatch(prompt_call)

    retried = _run(prompt_call, "example-run-one", attempt=2, dispatch=first)
    reran = _run(prompt_call, "example-run-two", dispatch=second)

    assert [retried, reran] == [False, True]
    assert [event.event_id for event in events] == [
        _expected_event_id(prompt_call, "example-run-one"),
        _expected_event_id(prompt_call, "example-run-two"),
    ]
    prompt_call.refresh_from_db()
    # Only the two intended activities started a session.
    assert prompt_call.call_metadata["chat_session_id"] == "example-session-2"


def test_a_terminal_delivery_does_not_inherit_a_new_run_id(
    prompt_call, conversation, record_text_events
):
    events, _, _ = record_text_events
    send_message = chat_sim.send_message_to_chat

    def send_and_queue(**kwargs):
        return send_message(**{**kwargs, "store_sync": False})

    first = _dispatch(prompt_call)
    with (
        patch.object(chat_sim, "send_message_to_chat", side_effect=send_and_queue),
        patch.object(chat_tasks.store_chat_messages, "apply_async") as enqueue,
    ):
        assert _run(prompt_call, "example-run-one", dispatch=first) is True
    enqueue.assert_called_once()
    queued = enqueue.call_args.kwargs
    store = chat_tasks.store_chat_messages._original_func
    store(*queued["args"], **queued.get("kwargs", {}))
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    assert {event.event_id for event in events} == {
        _expected_event_id(prompt_call, "example-run-one")
    }
    events.clear()
    _reset_for_another_pass(prompt_call)
    second = _dispatch(prompt_call)

    observed = []

    def replay_first_delivery():
        store(*queued["args"], **queued.get("kwargs", {}))
        prompt_call.refresh_from_db()
        observed.append(
            (
                prompt_call.status,
                ChatMessageModel.objects.filter(call_execution=prompt_call).count(),
            )
        )

    conversation.on_send = replay_first_delivery
    assert _run(prompt_call, "example-run-two", dispatch=second) is True

    assert [event.event_id for event in events] == [
        _expected_event_id(prompt_call, "example-run-two")
    ]
    assert observed == [(CallExecution.CallStatus.ONGOING, 1)]
    assert set(
        ChatMessageModel.objects.filter(call_execution=prompt_call).values_list(
            "session_id", flat=True
        )
    ) == {"example-session-2"}


@pytest.mark.parametrize("workflow_run", ["example-run-one", None], ids=["known", "missing"])
def test_a_prompt_chat_recovers_from_a_transient_publish_failure(
    monkeypatch,
    prompt_call,
    conversation,
    record_text_events,
    workflow_run,
    prompt_chat_usage_stream,
):
    _, build_event, legacy_recorder = record_text_events
    sent = []
    accepted = []

    def flaky_publish(event):
        sent.append(event)
        if len(sent) == 1:
            raise TimeoutError("Example publisher timed out")
        accepted.append(event)
        prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr("ee.usage.services.emitter.emit", flaky_publish)

    assert _run(prompt_call, workflow_run) is True

    assert len(accepted) == 1
    assert len(sent) == 2
    assert sent[0] is sent[1]
    build_event.assert_called_once()
    legacy_recorder.assert_called_once()


@pytest.fixture
def provider_conversation(monkeypatch, conversation):
    conversation.real_start = True
    conversation.agent_text = "abc"
    conversation.simulator_text = "abcdef"
    session_numbers = count(1)
    conversation.provider.provider = SimpleNamespace(value="example-provider")
    conversation.provider.create_assistant = Mock(
        return_value=SimpleNamespace(success=True, assistant_id="example-assistant")
    )
    conversation.provider.create_session = Mock(
        side_effect=lambda **kwargs: SimpleNamespace(
            success=True, session_id=f"provider-session-{next(session_numbers)}"
        )
    )
    monkeypatch.setattr(
        SimulationExecutor, "_check_call_balance", lambda *args, **kw: (True, 0, 0, None)
    )
    monkeypatch.setattr(chat_sim, "get_chat_initial_message", lambda call: ("a", "test"))
    monkeypatch.setattr("ee.agenthub.traceerroragent.token_utils.estimate_tokens_text", len)
    monkeypatch.setattr("simulate.utils.chat_simulation.estimate_tokens_text", len)
    return conversation


@pytest.fixture
def rerun_prompt_call(prompt_call, auth_client):
    run_test = prompt_call.test_execution.run_test
    template = PromptTemplate.objects.create(
        name="Rerunnable example prompt",
        organization=run_test.organization,
        workspace=run_test.workspace,
    )
    run_test.prompt_template = template
    run_test.prompt_version = PromptVersion.objects.create(
        original_template=template, template_version="v1"
    )
    run_test.save(update_fields=["prompt_template", "prompt_version"])
    SimulationExecution.objects.filter(pk=prompt_call.test_execution_id).update(
        status=SimulationExecution.ExecutionStatus.RUNNING
    )

    def rerun(*, whole_execution=False):
        CallExecution.objects.filter(pk=prompt_call.pk).update(
            status=CallExecution.CallStatus.CANCELLED
        )
        if whole_execution:
            SimulationExecution.objects.filter(pk=prompt_call.test_execution_id).update(
                status=SimulationExecution.ExecutionStatus.COMPLETED
            )
            url = f"/simulate/run-tests/{run_test.id}/rerun-test-executions/"
            ids = {"test_execution_ids": [str(prompt_call.test_execution_id)]}
        else:
            url = f"/simulate/test-executions/{prompt_call.test_execution_id}/rerun-calls/"
            ids = {"call_execution_ids": [str(prompt_call.id)]}
        response = auth_client.post(url, {"rerun_type": "call_and_eval", **ids}, format="json")
        assert response.status_code == 200, response.content
        result = response.json()
        if whole_execution:
            (result,) = result["results"]
        assert result["successful_reruns"] == [str(prompt_call.id)], result
        with patch.object(chat_tasks.run_single_prompt_chat, "apply_async") as enqueue:
            assert chat_tasks.process_prompt_based_chat_simulations() == 1
        enqueue.assert_called_once()
        return enqueue.call_args.kwargs

    return rerun


def _deliver_prompt_chat(dispatch, workflow_run):
    with (
        patch("temporalio.activity.in_activity", return_value=True),
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_run_id=workflow_run),
            side_effect=(
                RuntimeError("Unreadable workflow run") if workflow_run is None else None
            ),
        ),
    ):
        return chat_tasks.run_single_prompt_chat(*dispatch["args"], **dispatch["kwargs"])


def _assert_rerun_keeps_claim_and_records_usage(call, old_return, rerun, events):
    call.refresh_from_db()
    claim = rerun["kwargs"]["claim_token"]
    claim_replaced = call.call_metadata[chat_tasks.PROMPT_CHAT_CLAIM_KEY] != claim
    new_return = _deliver_prompt_chat(rerun, "example-run-two")
    observation = {
        "claim_replaced": claim_replaced,
        "old_return": old_return,
        "new_return": new_return,
        "all_events": [event.amount for event in events],
    }
    assert (claim_replaced, old_return, new_return) == (False, False, True), observation
    assert [
        event.amount
        for event in events
        if event.event_id == _expected_event_id(call, "example-run-two")
    ] == [10.0], observation
    assert len(bytes.fromhex(claim)) == 32


def test_late_provider_session_cannot_replace_rerun_claim(
    prompt_call, provider_conversation, rerun_prompt_call, record_text_events
):
    events, _, _ = record_text_events
    original = _dispatch(prompt_call)
    reruns = []

    def create_session(**kwargs):
        if not reruns:
            reruns.append(rerun_prompt_call())
        return SimpleNamespace(success=True, session_id="example-session")

    provider_conversation.provider.create_session.side_effect = create_session
    old_return = _deliver_prompt_chat(original, "example-run-one")

    _assert_rerun_keeps_claim_and_records_usage(prompt_call, old_return, reruns[0], events)


def test_late_provider_session_cannot_reopen_completed_attempt_with_unreadable_run(
    prompt_call, provider_conversation, record_text_events
):
    events, _, _ = record_text_events
    dispatch = _dispatch(prompt_call)
    create_session = provider_conversation.provider.create_session
    default_creation = create_session.side_effect
    resumed = []

    def finish_overlapping_attempt(**kwargs):
        create_session.side_effect = default_creation
        resumed.append(_deliver_prompt_chat(dispatch, "example-run-one"))
        prompt_call.refresh_from_db()
        assert prompt_call.status == CallExecution.CallStatus.COMPLETED
        return default_creation(**kwargs)

    create_session.side_effect = finish_overlapping_attempt
    old_return = _deliver_prompt_chat(dispatch, None)

    observation = {
        "old_return": old_return,
        "sends": len(events),
        "distinct": len({event.event_id for event in events}),
    }
    assert resumed == [True]
    assert old_return is False, observation
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    assert prompt_call.call_metadata["chat_session_id"] == "provider-session-1"
    completed_event_id = _expected_event_id(prompt_call, "example-run-one")
    assert [event.amount for event in events if event.event_id == completed_event_id] == [
        10.0
    ]
    assert all(
        event.amount < 10 for event in events if event.event_id != completed_event_id
    )


def test_empty_output_late_finalizer_preserves_new_claim(
    prompt_call, provider_conversation, rerun_prompt_call, record_text_events
):
    events, _, _ = record_text_events
    original = _dispatch(prompt_call)
    reruns = []
    provider_conversation.ending = "empty"

    def rerun_during_empty_response():
        reruns.append(rerun_prompt_call())
        provider_conversation.on_response = lambda: None
        provider_conversation.ending = "simulator"

    provider_conversation.on_response = rerun_during_empty_response
    old_return = _deliver_prompt_chat(original, "example-run-one")

    _assert_rerun_keeps_claim_and_records_usage(prompt_call, old_return, reruns[0], events)


def test_terminal_turn_settles_before_rerun_handoff(
    monkeypatch, prompt_call, provider_conversation, rerun_prompt_call, record_text_events
):
    events, _, legacy_recorder = record_text_events
    original = _dispatch(prompt_call)
    store = chat_tasks.store_chat_messages
    reruns = []
    messages = ChatMessageModel.objects.filter(call_execution=prompt_call)

    def rerun_before_store(*args, **kwargs):
        prompt_call.refresh_from_db()
        assert prompt_call.status == CallExecution.CallStatus.ANALYZING
        assert messages.count() == 1
        recorded_turns = prompt_call.call_metadata[PROMPT_CHAT_TURNS_KEY]
        reruns.append(rerun_prompt_call())
        assert not messages.exists()
        prompt_call.refresh_from_db()
        assert prompt_call.call_metadata[PROMPT_CHAT_TURNS_KEY] == recorded_turns
        reruns.append(prompt_call.call_metadata.copy())
        return store(*args, **kwargs)

    with monkeypatch.context() as patches:
        patches.setattr(chat_tasks, "store_chat_messages", rerun_before_store)
        old_return = _deliver_prompt_chat(original, "example-run-one")

    rerun, claimed_metadata = reruns
    prompt_call.refresh_from_db()
    assert prompt_call.call_metadata == {
        **claimed_metadata,
        "prompt_chat_usage_receipts": {
            _expected_event_id(prompt_call, "example-run-one"): {
                "run": "example-run-one",
                "amount": 10,
                "turns": 2,
                "state": "sent",
            }
        },
    }
    assert prompt_call.status == CallExecution.CallStatus.ONGOING
    assert not messages.exists()

    old_events = len(events)
    old_legacy = legacy_recorder.call_count
    new_return = _deliver_prompt_chat(rerun, "example-run-two")
    assert {
        "old_return": old_return,
        "old_events": old_events,
        "old_legacy": old_legacy,
        "new_return": new_return,
        "all_events": [event.amount for event in events],
    } == {
        "old_return": False,
        "old_events": 1,
        "old_legacy": 1,
        "new_return": True,
        "all_events": [10.0, 10.0],
    }
    assert [event.event_id for event in events] == [
        _expected_event_id(prompt_call, "example-run-one"),
        _expected_event_id(prompt_call, "example-run-two"),
    ]
    assert [event.properties["turns"] for event in events] == [2, 2]
    assert legacy_recorder.call_count == 2
    for legacy_call in legacy_recorder.call_args_list:
        config = legacy_call.kwargs["config"]
        assert (config["total_tokens"], config["no_of_agent_turns"]) == (10, 2)


def test_cancelled_terminal_turn_includes_completed_provider_work(
    prompt_call, provider_conversation, record_text_events
):
    events, _, legacy_recorder = record_text_events

    def stop_during_terminal_turn():
        CallExecution.objects.filter(pk=prompt_call.pk).update(
            status=CallExecution.CallStatus.CANCELLED
        )

    provider_conversation.on_send = stop_during_terminal_turn
    dispatch = _dispatch(prompt_call)
    assert _deliver_prompt_chat(dispatch, "example-run-one") is False

    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 1
    assert ([event.amount for event in events], legacy_recorder.call_count) == ([10.0], 1)
    assert events[0].properties["turns"] == 2
    assert events[0].event_id == _expected_event_id(prompt_call, "example-run-one")


def test_terminal_usage_survives_storage_rollback_at_legacy_adapter(
    prompt_call, provider_conversation, record_text_events
):
    events, _, legacy_recorder = record_text_events
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE TEMP TABLE example_turn_guard (turns integer CHECK (turns < 0)) "
            "ON COMMIT DROP"
        )

    def reject_legacy_write(**kwargs):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO example_turn_guard (turns) VALUES (%s)",
                [kwargs["config"]["no_of_agent_turns"]],
            )

    legacy_recorder.side_effect = reject_legacy_write
    dispatch = _dispatch(prompt_call)
    _deliver_prompt_chat(dispatch, "example-run-one")

    persisted_rows = ChatMessageModel.objects.filter(call_execution=prompt_call).count()
    assert (persisted_rows, [event.amount for event in events]) == (1, [10.0])
    legacy_recorder.assert_called_once()
    assert events[0].properties["turns"] == 2
    assert events[0].event_id == _expected_event_id(prompt_call, "example-run-one")


class _ExampleWorkerLost(BaseException):
    pass


def test_same_claim_redelivery_finishes_terminal_turn_interrupted_before_storage(
    monkeypatch, prompt_call, provider_conversation, record_text_events
):
    events, _, legacy_recorder = record_text_events
    dispatch = _dispatch(prompt_call)

    def interrupt_before_store(*args, **kwargs):
        prompt_call.refresh_from_db()
        assert prompt_call.status == CallExecution.CallStatus.ANALYZING
        assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 1
        raise _ExampleWorkerLost

    with monkeypatch.context() as patches:
        patches.setattr(chat_tasks, "store_chat_messages", interrupt_before_store)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_prompt_chat(dispatch, "example-run-one")
    assert not events
    legacy_recorder.assert_not_called()

    retry = _deliver_prompt_chat(dispatch, "example-run-one")
    observed = {"retry": retry, "events": [event.amount for event in events]}
    assert observed == {"retry": True, "events": [10.0]}, observed
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    event_id = _expected_event_id(prompt_call, "example-run-one")
    assert events[0].event_id == event_id
    assert prompt_call.call_metadata["prompt_chat_usage_receipts"][event_id] == {
        "run": "example-run-one",
        "amount": 10,
        "turns": 2,
        "state": "sent",
    }
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 3
    legacy_recorder.assert_called_once()
    assert provider_conversation.provider.create_session.call_count == 1
    _deliver_prompt_chat(dispatch, "example-run-one")
    assert len(events) == 1
    chat_tasks._run_simulate_evaluations_task.apply_async.assert_called_once()


@pytest.mark.parametrize(
    "delivery",
    ["same_claim", "rerun", "whole_rerun"],
    ids=["same-claim", "rerun", "whole-rerun"],
)
def test_exhausted_publish_retries_leave_frozen_usage_for_the_next_delivery(
    monkeypatch,
    prompt_call,
    provider_conversation,
    rerun_prompt_call,
    record_text_events,
    prompt_chat_usage_stream,
    delivery,
):
    _, _, legacy_recorder = record_text_events
    attempts = []
    accepted = {}

    def publish(event):
        attempts.append((event.event_id, event.amount))
        if len(attempts) <= 2:
            raise TimeoutError("Example publisher timed out")
        accepted.setdefault(event.event_id, event.amount)
        prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr("ee.usage.services.emitter.emit", publish)
    dispatch = _dispatch(prompt_call)
    failed_visibly = False
    try:
        _deliver_prompt_chat(dispatch, "example-run-one")
    except Exception:
        failed_visibly = True
    prompt_call.refresh_from_db()
    event_id = _expected_event_id(prompt_call, "example-run-one")
    pending = prompt_call.call_metadata.get("prompt_chat_usage_receipts", {}).get(event_id)
    assert len(attempts) == 2
    assert not accepted

    if delivery == "same_claim":
        retry = _deliver_prompt_chat(dispatch, "example-run-one")
    else:
        retry = _deliver_prompt_chat(
            rerun_prompt_call(whole_execution=delivery == "whole_rerun"), "example-run-two"
        )

    observed = {
        "failed_sends": 2,
        "failed_visibly": failed_visibly,
        "retry": retry,
        "accepted": accepted.get(event_id),
    }
    assert observed == {
        "failed_sends": 2,
        "failed_visibly": True,
        "retry": True,
        "accepted": 10.0,
    }, observed
    assert pending == {
        "run": "example-run-one",
        "amount": 10,
        "turns": 2,
        "state": "pending",
    }
    assert [amount for key, amount in attempts if key == event_id] == [10.0, 10.0, 10.0]
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    receipts = prompt_call.call_metadata["prompt_chat_usage_receipts"]
    assert receipts[event_id] == {**pending, "state": "sent"}
    expected_ids = {event_id}
    if delivery != "same_claim":
        expected_ids.add(_expected_event_id(prompt_call, "example-run-two"))
    assert set(accepted) == set(receipts) == expected_ids
    assert legacy_recorder.call_count == len(expected_ids)


def test_redelivering_unkeyed_usage_reuses_its_first_generated_id(
    monkeypatch,
    prompt_call,
    provider_conversation,
    record_text_events,
    prompt_chat_usage_stream,
):
    _, build_event, legacy_recorder = record_text_events
    attempts = []

    def publish(event):
        attempts.append(event)
        if len(attempts) <= 2:
            raise TimeoutError("Example publisher timed out")
        prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr("ee.usage.services.emitter.emit", publish)
    dispatch = _dispatch(prompt_call)
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _run(prompt_call, None, dispatch=dispatch)

    build_event.assert_called_once()
    assert "event_id" not in build_event.call_args.kwargs
    assert _run(prompt_call, None, 2, dispatch=dispatch) is True
    assert len(attempts) == 3
    assert {event.event_id for event in attempts} == {attempts[0].event_id}
    assert [event.amount for event in attempts] == [10.0, 10.0, 10.0]
    legacy_recorder.assert_called_once()


def test_same_claim_redelivery_finishes_an_interrupted_empty_response_finalizer(
    monkeypatch, prompt_call, provider_conversation, record_text_events
):
    events, _, legacy_recorder = record_text_events
    provider_conversation.ending = "empty"
    dispatch = _dispatch(prompt_call)

    def interrupt_finalizer(*args, **kwargs):
        prompt_call.refresh_from_db()
        assert prompt_call.status == CallExecution.CallStatus.ANALYZING
        raise _ExampleWorkerLost

    with monkeypatch.context() as patches:
        patches.setattr(chat_tasks, "store_chat_messages", interrupt_finalizer)
        with pytest.raises(_ExampleWorkerLost):
            _deliver_prompt_chat(dispatch, "example-run-one")
    assert not events

    assert _deliver_prompt_chat(dispatch, "example-run-one") is True
    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 1
    (event,) = events
    assert event.amount == 1
    assert event.event_id == _expected_event_id(prompt_call, "example-run-one")
    legacy_recorder.assert_called_once()
    chat_tasks._run_simulate_evaluations_task.apply_async.assert_called_once()


@pytest.fixture
def receipt_conversation(monkeypatch, prompt_call):
    prompt_call.call_metadata = {"initial_message": "a"}
    prompt_call.save(update_fields=["call_metadata"])
    config = SimpleNamespace(
        ending="simulator", on_response=lambda: None, on_send=lambda: None, enqueued=[]
    )
    sessions = count(1)

    def respond(history):
        content = "" if config.ending == "empty" else "a a a"
        config.on_response()
        return {"content": content}

    def send(**kwargs):
        config.on_send()
        return SimpleNamespace(
            success=True,
            input_messages=kwargs["messages"],
            output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="a a a a a a")],
            has_chat_ended=config.ending == "simulator",
            ended_reason=None,
        )

    config.provider = SimpleNamespace(
        provider=SimpleNamespace(value="example-provider"),
        create_assistant=lambda **kwargs: SimpleNamespace(
            success=True, assistant_id="example-assistant"
        ),
        create_session=Mock(
            side_effect=lambda **kwargs: SimpleNamespace(
                success=True, session_id=f"provider-session-{next(sessions)}"
            )
        ),
        get_session=lambda session: SimpleNamespace(success=True, messages=[]),
        send_message=send,
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: config.provider)
    monkeypatch.setattr(
        "simulate.services.prompt_based_agent_adapter.create_adapter_from_call_execution",
        lambda *args, **kwargs: SimpleNamespace(generate_response=respond),
    )
    monkeypatch.setattr(
        "ee.evals.llm.agent_evaluator.evaluator.AgentEvaluator",
        lambda **kwargs: SimpleNamespace(
            run=lambda **kwargs: SimpleNamespace(eval_results=[{"data": {"result": 8}}])
        ),
    )

    def capture_enqueue(name, **kwargs):
        config.enqueued.append(name)
        return "example-workflow"

    monkeypatch.setattr("tfc.temporal.drop_in.runner.start_activity", capture_enqueue)
    return config


def _deliver_receipt_activity(dispatch, run):
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_run_id=run or "")
    return env.run(
        chat_tasks.run_single_prompt_chat, *dispatch["args"], **dispatch["kwargs"]
    )


@pytest.fixture
def publisher_outage(monkeypatch, prompt_chat_usage_stream):
    from ee.usage.schemas.event_types import BillingEventType

    publisher = SimpleNamespace(available=False, sends=[], accepted={})

    def emit(event):
        if event.event_type != BillingEventType.TEXT_CALL:
            return
        publisher.sends.append((event.event_id, event.amount))
        if not publisher.available:
            raise TimeoutError("Example publisher unavailable")
        # Consumer contract: the first event for an ID wins.
        publisher.accepted.setdefault(event.event_id, event.amount)
        prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr("ee.usage.services.emitter.emit", emit)
    return publisher


def _receipts(call):
    call.refresh_from_db()
    return call.call_metadata.get("prompt_chat_usage_receipts", {})


@pytest.mark.django_db(transaction=True)
def test_stopped_terminal_turn_is_replayed_after_a_publisher_outage(
    prompt_call, auth_client, receipt_conversation, publisher_outage
):
    dispatch = _dispatch(prompt_call)
    run = "example-stopped-run"
    event_id = _expected_event_id(prompt_call, run)

    def stop_while_sending():
        response = auth_client.post(
            f"/simulate/test-executions/{prompt_call.test_execution_id}/cancel/",
            {},
            format="json",
        )
        assert response.status_code == 200, response.content

    receipt_conversation.on_send = stop_while_sending
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _deliver_receipt_activity(dispatch, run)
    pending = _receipts(prompt_call).get(event_id)
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED
    assert publisher_outage.sends == [(event_id, 10.0)] * 2
    assert not publisher_outage.accepted

    # A redelivery while still offline must also fail visibly, before the
    # closed status can turn a publish failure into a successful activity.
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _deliver_receipt_activity(dispatch, run)
    publisher_outage.available = True
    assert _deliver_receipt_activity(dispatch, run) is False
    assert publisher_outage.accepted == {event_id: 10.0}
    assert publisher_outage.sends == [(event_id, 10.0)] * 5
    assert pending == {"run": run, "amount": 10, "turns": 2, "state": "pending"}
    assert _receipts(prompt_call)[event_id] == {**pending, "state": "sent"}
    assert prompt_call.status == CallExecution.CallStatus.CANCELLED
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 1


@pytest.mark.django_db(transaction=True)
def test_stale_finalizer_usage_survives_an_outage_and_old_redelivery(
    prompt_call, receipt_conversation, rerun_prompt_call, publisher_outage
):
    dispatch = _dispatch(prompt_call)
    old_run = "example-old-run"
    old_id = _expected_event_id(prompt_call, old_run)
    response_count = count(1)
    reruns = []
    receipt_conversation.ending = "continue"

    def rerun_on_second_response():
        if next(response_count) == 2:
            reruns.append(rerun_prompt_call())

    # Return an empty response after the real rerun view has replaced the claim.
    def after_first_send():
        receipt_conversation.ending = "empty"

    receipt_conversation.on_send = after_first_send
    receipt_conversation.on_response = rerun_on_second_response
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _deliver_receipt_activity(dispatch, old_run)
    pending = _receipts(prompt_call).get(old_id)
    assert prompt_call.call_metadata[chat_tasks.PROMPT_CHAT_CLAIM_KEY] == reruns[0][
        "kwargs"
    ]["claim_token"]
    assert not ChatMessageModel.objects.filter(call_execution=prompt_call).exists()

    publisher_outage.available = True
    assert _deliver_receipt_activity(dispatch, old_run) is False
    assert publisher_outage.sends == [(old_id, 10.0)] * 3
    assert publisher_outage.accepted == {old_id: 10.0}
    assert pending == {"run": old_run, "amount": 10, "turns": 2, "state": "pending"}
    assert _receipts(prompt_call)[old_id] == {**pending, "state": "sent"}
    assert prompt_call.status == CallExecution.CallStatus.ONGOING


@pytest.mark.django_db(transaction=True)
def test_late_opening_uses_an_already_frozen_terminal_amount(
    prompt_call, receipt_conversation, publisher_outage
):
    dispatch = _dispatch(prompt_call)
    run = "example-overlap-run"
    event_id = _expected_event_id(prompt_call, run)
    create_session = receipt_conversation.provider.create_session
    create = create_session.side_effect

    def finish_retry_before_returning_opening(**kwargs):
        create_session.side_effect = create
        with pytest.raises(chat_tasks.PromptChatUsagePublishError):
            _deliver_receipt_activity(dispatch, run)
        assert _receipts(prompt_call)[event_id]["state"] == "pending"
        assert prompt_call.status == CallExecution.CallStatus.COMPLETED
        publisher_outage.available = True
        return create(**kwargs)

    create_session.side_effect = finish_retry_before_returning_opening
    assert _deliver_receipt_activity(dispatch, run) is False
    assert publisher_outage.accepted == {event_id: 10.0}
    assert publisher_outage.sends == [(event_id, 10.0)] * 3
    assert _receipts(prompt_call)[event_id]["state"] == "sent"
    assert _deliver_receipt_activity(dispatch, run) is True
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 3


@pytest.mark.django_db(transaction=True)
def test_superseded_delivery_flushes_its_pending_receipt(
    prompt_call, receipt_conversation, rerun_prompt_call, publisher_outage
):
    dispatch = _dispatch(prompt_call)
    old_run = "example-old-run"
    old_id = _expected_event_id(prompt_call, old_run)
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _deliver_receipt_activity(dispatch, old_run)
    rerun_prompt_call()
    # Both the first activity and the rerun dispatcher saw the outage.
    assert publisher_outage.sends == [(old_id, 10.0)] * 4
    before = _receipts(prompt_call)
    metadata = dict(prompt_call.call_metadata)

    publisher_outage.available = True
    assert _deliver_receipt_activity(dispatch, old_run) is False
    assert publisher_outage.sends == [(old_id, 10.0)] * 5
    assert publisher_outage.accepted == {old_id: 10.0}
    assert _receipts(prompt_call) == {old_id: {**before[old_id], "state": "sent"}}
    assert prompt_call.call_metadata == {
        **metadata,
        "prompt_chat_usage_receipts": {old_id: {**before[old_id], "state": "sent"}},
    }
    assert prompt_call.status == CallExecution.CallStatus.ONGOING


def _locks_call_row(sql):
    return '"simulate_call_execution"' in sql and "FOR UPDATE" in sql


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("first_run", "retry_run"),
    [(None, "example-readable-run"), ("example-readable-run", None)],
    ids=["becomes-readable", "becomes-unreadable"],
)
def test_terminal_recovery_survives_changed_run_readability(
    prompt_call, receipt_conversation, publisher_outage, first_run, retry_run
):
    dispatch = _dispatch(prompt_call)

    def exit_before_terminal_store(execute, sql, params, many, context):
        if _locks_call_row(sql) and "FOR UPDATE OF" in sql:
            assert prompt_call.pk in params
            raise _ExampleWorkerLost
        return execute(sql, params, many, context)

    # Stop before the store's SELECT, after the activity has saved its terminal
    # work. All SQL before this interruption is executed by the real activity.
    with connection.execute_wrapper(exit_before_terminal_store):
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, first_run)
    ((key, pending),) = _receipts(prompt_call).items()
    assert pending == {"run": first_run, "amount": 10, "turns": 2, "state": "pending"}
    assert prompt_call.status == CallExecution.CallStatus.ANALYZING

    publisher_outage.available = True
    assert _deliver_receipt_activity(dispatch, retry_run) is True
    (event_id,) = publisher_outage.accepted
    assert publisher_outage.sends == [(event_id, 10.0)]
    if first_run is not None:
        assert event_id == _expected_event_id(prompt_call, first_run)
    assert _receipts(prompt_call)[key]["state"] == "sent"
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 3
    receipt_conversation.provider.create_session.assert_called_once()
    assert _deliver_receipt_activity(dispatch, retry_run) is True
    assert len(publisher_outage.sends) == 1


@pytest.mark.django_db(transaction=True)
def test_locked_ongoing_recheck_recovers_a_concurrent_terminal_commit(
    prompt_call, receipt_conversation, publisher_outage
):
    dispatch = _dispatch(prompt_call)
    run = "example-overlap-run"
    event_id = _expected_event_id(prompt_call, run)
    retry_at_lock = Event()
    terminal_committed = Event()
    publisher_outage.available = True

    def pause_retry_before_lock(execute, sql, params, many, context):
        if not retry_at_lock.is_set() and _locks_call_row(sql):
            retry_at_lock.set()
            assert terminal_committed.wait(10), "Terminal turn did not commit"
        return execute(sql, params, many, context)

    def retry():
        try:
            with connection.execute_wrapper(pause_retry_before_lock):
                return _deliver_receipt_activity(dispatch, run)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending_retry = []
        retry_results = []

        def start_retry_during_send():
            pending_retry.append(executor.submit(retry))
            assert retry_at_lock.wait(10), "Retry never reached its locked recheck"

        def yield_store_to_retry(execute, sql, params, many, context):
            if _locks_call_row(sql) and "FOR UPDATE OF" in sql:
                assert _receipts(prompt_call)[event_id]["state"] == "pending"
                assert prompt_call.status == CallExecution.CallStatus.ANALYZING
                terminal_committed.set()
                retry_results.append(pending_retry[0].result(timeout=10))
                raise _ExampleWorkerLost
            return execute(sql, params, many, context)

        receipt_conversation.on_send = start_retry_during_send
        with connection.execute_wrapper(yield_store_to_retry):
            with pytest.raises(_ExampleWorkerLost):
                _deliver_receipt_activity(dispatch, run)

    assert retry_results == [True]
    assert publisher_outage.sends == [(event_id, 10.0)]
    assert _receipts(prompt_call)[event_id]["state"] == "sent"
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 3
    receipt_conversation.provider.create_session.assert_called_once()
    assert receipt_conversation.enqueued.count(
        chat_tasks._run_simulate_evaluations_task.name
    ) == 1


@pytest.mark.django_db(transaction=True)
def test_provider_failure_after_a_completed_turn_freezes_usage(
    prompt_call, receipt_conversation, publisher_outage
):
    dispatch = _dispatch(prompt_call)
    run = "example-failed-run"
    event_id = _expected_event_id(prompt_call, run)
    receipt_conversation.ending = "continue"
    responses = count(1)

    def fail_after_first_turn():
        if next(responses) == 2:
            raise TimeoutError("Example model unavailable")

    receipt_conversation.on_response = fail_after_first_turn
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _deliver_receipt_activity(dispatch, run)
    pending = _receipts(prompt_call).get(event_id)
    assert prompt_call.status == CallExecution.CallStatus.FAILED
    assert ChatMessageModel.objects.filter(call_execution=prompt_call).count() == 3

    publisher_outage.available = True
    assert _deliver_receipt_activity(dispatch, run) is False
    assert publisher_outage.sends == [(event_id, 10.0)] * 3
    assert publisher_outage.accepted == {event_id: 10.0}
    assert pending == {"run": run, "amount": 10, "turns": 2, "state": "pending"}
    assert _receipts(prompt_call)[event_id]["state"] == "sent"
    assert prompt_call.status == CallExecution.CallStatus.FAILED


@pytest.mark.django_db(transaction=True)
def test_late_provider_exception_keeps_the_successful_retry_and_its_own_usage(
    prompt_call, receipt_conversation, rerun_prompt_call, publisher_outage
):
    dispatch = _dispatch(prompt_call)
    old_run, new_run = "example-old-run", "example-new-run"
    old_id = _expected_event_id(prompt_call, old_run)
    new_id = _expected_event_id(prompt_call, new_run)
    publisher_outage.available = True

    def raise_after_the_retry_succeeds():
        receipt_conversation.on_send = lambda: None
        assert _deliver_receipt_activity(rerun_prompt_call(), new_run) is True
        publisher_outage.available = False
        raise TimeoutError("Example simulator unavailable")

    receipt_conversation.on_send = raise_after_the_retry_succeeds
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _deliver_receipt_activity(dispatch, old_run)
    receipts = _receipts(prompt_call)
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    assert prompt_call.call_metadata[chat_tasks.PROMPT_CHAT_USAGE_RUN_KEY] == new_run
    assert prompt_call.call_metadata["chat_session_id"] == "provider-session-2"
    assert prompt_call.ended_reason is None
    assert publisher_outage.accepted == {new_id: 10.0}

    publisher_outage.available = True
    assert _deliver_receipt_activity(dispatch, old_run) is False
    assert publisher_outage.accepted == {old_id: 4.0, new_id: 10.0}
    assert receipts[old_id] == {
        "run": old_run,
        "amount": 4,
        "turns": 1,
        "state": "pending",
    }
    assert _receipts(prompt_call)[old_id]["state"] == "sent"
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_swallowed_publisher_failure_leaves_receipt_pending_for_redelivery(
    monkeypatch, prompt_call, receipt_conversation, prompt_chat_usage_stream
):
    dispatch = _dispatch(prompt_call)
    run = "example-silent-outage-run"
    event_id = _expected_event_id(prompt_call, run)
    monkeypatch.setattr("ee.usage.services.emitter.emit", lambda event: None)
    failed_visibly = False
    try:
        _deliver_receipt_activity(dispatch, run)
    except chat_tasks.PromptChatUsagePublishError:
        failed_visibly = True

    assert _receipts(prompt_call)[event_id]["state"] == "pending"
    assert failed_visibly
    assert prompt_chat_usage_stream.event_ids() == []

    monkeypatch.setattr(
        "ee.usage.services.emitter.emit", prompt_chat_usage_stream.acknowledge
    )
    assert _deliver_receipt_activity(dispatch, run) is True
    assert prompt_chat_usage_stream.event_ids() == [str(event_id)]
    assert _receipts(prompt_call)[event_id]["state"] == "sent"


@pytest.mark.django_db(transaction=True)
def test_same_claim_redelivery_settles_completed_turns_from_both_workers(
    monkeypatch, prompt_call, receipt_conversation, record_text_events
):
    events, _, legacy_recorder = record_text_events
    dispatch = _dispatch(prompt_call)
    run = "example-interrupted-conversation-run"
    event_id = _expected_event_id(prompt_call, run)
    receipt_conversation.ending = "continue"
    stores = count(1)
    store = chat_tasks.store_chat_messages

    def lose_worker_after_second_provider_turn(*args, **kwargs):
        if next(stores) == 2:
            raise _ExampleWorkerLost
        return store(*args, **kwargs)

    with monkeypatch.context() as patches:
        patches.setattr(
            chat_tasks, "store_chat_messages", lose_worker_after_second_provider_turn
        )
        with pytest.raises(_ExampleWorkerLost):
            _deliver_receipt_activity(dispatch, run)
    assert _receipts(prompt_call) == {}
    assert not events
    assert ChatMessageModel.objects.filter(
        call_execution=prompt_call, role=ChatMessageModel.RoleChoices.ASSISTANT
    ).count() == 1

    # The retry redoes the unstored second turn, then finishes a third turn.
    # The redone turn deliberately has a different amount: the first completed
    # turn wins, so it can neither be replaced nor counted twice.
    send = receipt_conversation.provider.send_message
    sends = count(1)

    def resume_provider(**kwargs):
        turn = next(sends)
        receipt_conversation.ending = "simulator" if turn == 2 else "continue"
        result = send(**kwargs)
        if turn == 1:
            result.output_messages[0].content = "a a a a a a a"
        return result

    receipt_conversation.provider.send_message = resume_provider
    assert _deliver_receipt_activity(dispatch, run) is True
    receipt = _receipts(prompt_call)[event_id]
    assert (receipt["amount"], receipt["turns"]) == (28, 4)
    assert receipt["state"] == "sent"
    assert [(event.event_id, event.amount) for event in events] == [(event_id, 28.0)]
    legacy_recorder.assert_called_once()
    config = legacy_recorder.call_args.kwargs["config"]
    assert (config["total_tokens"], config["no_of_agent_turns"]) == (28, 4)


@pytest.mark.django_db(transaction=True)
def test_registered_prompt_chat_sweep_replays_pending_receipt_without_redelivery(
    monkeypatch, prompt_call, receipt_conversation, prompt_chat_usage_stream
):
    from asgiref.sync import async_to_sync

    from tfc.temporal.common.registry import _import_temporal_activity_modules
    from tfc.temporal.drop_in.decorator import get_temporal_activities
    from tfc.temporal.schedules import ALL_SCHEDULES

    dispatch = _dispatch(prompt_call)
    run = "example-sweep-run"
    event_id = _expected_event_id(prompt_call, run)
    monkeypatch.setattr("ee.usage.services.emitter.emit", lambda event: None)
    with pytest.raises(chat_tasks.PromptChatUsagePublishError):
        _deliver_receipt_activity(dispatch, run)
    assert _receipts(prompt_call)[event_id]["state"] == "pending"
    assert prompt_chat_usage_stream.event_ids() == []

    monkeypatch.setattr(
        "ee.usage.services.emitter.emit", prompt_chat_usage_stream.acknowledge
    )
    name = "flush_pending_prompt_chat_usage"
    _import_temporal_activity_modules()
    worker_activity = next(
        (
            activity
            for activity in get_temporal_activities(queue="tasks_s")
            if activity.__temporal_activity_definition.name == name
        ),
        None,
    )
    assert worker_activity is not None, (
        "Prompt chat receipt sweep is not registered on tasks_s"
    )

    @async_to_sync
    async def sweep():
        return await ActivityEnvironment().run(worker_activity, {})

    assert sweep()["result"] == {"scanned": 1, "publish_failures": 0}
    assert prompt_chat_usage_stream.event_ids() == [str(event_id)]
    assert _receipts(prompt_call)[event_id]["state"] == "sent"
    assert sweep()["result"] == {"scanned": 0, "publish_failures": 0}
    assert prompt_chat_usage_stream.event_ids() == [str(event_id)]
    receipt_conversation.provider.create_session.assert_called_once()

    schedules = [
        schedule for schedule in ALL_SCHEDULES if schedule.activity_name == name
    ]
    assert len(schedules) == 1
    assert (schedules[0].interval_seconds, schedules[0].queue) == (60, "tasks_s")
