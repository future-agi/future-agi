"""A lost prompt-chat activity reply is not a new conversation."""

from dataclasses import replace
from itertools import count
from types import SimpleNamespace
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from temporalio.testing import ActivityEnvironment

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import CallExecution, RunTest, Scenarios
from simulate.models.chat_message import ChatMessageModel
from simulate.models.test_execution import TestExecution as SimulationExecution
from simulate.pydantic_schemas.chat import ChatMessage, ChatRole
from simulate.services import chat_sim
from simulate.services.types.chat import ChatProviderChoices
from simulate.tasks import chat_sim as chat_tasks
from tfc.temporal.drop_in.decorator import get_temporal_activities

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]


class WorkerLost(BaseException):
    """Abrupt worker exit, not a recoverable publisher or heartbeat error."""


@pytest.fixture
def prompt_call(organization, workspace):
    template = PromptTemplate.objects.create(
        name="Example chat prompt", organization=organization, workspace=workspace
    )
    version = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=[
            {
                "messages": [{"role": "system", "content": "Reply to the customer."}],
                "configuration": {"model": "gpt-4o-mini"},
            }
        ],
    )
    run = RunTest.objects.create(
        name="Example prompt chat",
        source_type=RunTest.SourceTypes.PROMPT,
        organization=organization,
        workspace=workspace,
        prompt_template=template,
        prompt_version=version,
    )
    scenario = Scenarios.objects.create(
        name="Example prompt scenario", organization=organization, workspace=workspace
    )
    run.scenarios.add(scenario)
    execution = SimulationExecution.objects.create(run_test=run, total_calls=1)
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.REGISTERED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={"prompt_version_id": str(version.id)},
    )


@pytest.fixture
def chat_provider(monkeypatch):
    sessions = count(1)

    def send_message(*, session_id, messages):
        return SimpleNamespace(
            success=True,
            input_messages=messages,
            output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Thanks!")],
            has_chat_ended=True,
            ended_reason=None,
        )

    provider = SimpleNamespace(
        provider=ChatProviderChoices.FUTUREAGI,
        create_assistant=lambda **kwargs: SimpleNamespace(
            success=True, assistant_id="example-assistant"
        ),
        create_session=lambda **kwargs: SimpleNamespace(
            success=True, session_id=f"example-session-{next(sessions)}"
        ),
        get_session=lambda session_id: SimpleNamespace(success=True, messages=[]),
        send_message=send_message,
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: provider)
    monkeypatch.setattr(
        "simulate.services.prompt_based_agent_adapter.RunPrompt",
        lambda **kwargs: SimpleNamespace(litellm_response=lambda: ("Hello!", {})),
    )
    monkeypatch.setattr(
        "ee.evals.llm.agent_evaluator.evaluator.AgentEvaluator",
        lambda **kwargs: SimpleNamespace(
            run=lambda **kwargs: SimpleNamespace(eval_results=[{"data": {"result": 8}}])
        ),
    )


@pytest.fixture
def scheduled_chats(monkeypatch):
    scheduled = []

    def capture_start(name, *, args, kwargs, **options):
        if name == chat_tasks.run_single_prompt_chat.name:
            scheduled.append({"args": args, "kwargs": kwargs})
        return "example-workflow"

    monkeypatch.setattr("tfc.temporal.drop_in.runner.start_activity", capture_start)
    return scheduled


def _dispatch(scheduled, call):
    assert chat_tasks.process_prompt_based_chat_simulations() == 1
    (payload,) = scheduled
    scheduled.clear()
    assert tuple(payload["args"]) == (str(call.id),)
    return payload


def _attempt(worker_activity, payload, run_id, attempt=1, on_heartbeat=None):
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        activity_type=chat_tasks.run_single_prompt_chat.name,
        workflow_run_id=run_id,
        attempt=attempt,
    )
    if on_heartbeat is not None:
        env.on_heartbeat = on_heartbeat

    async def run():
        return await env.run(worker_activity, payload)

    return async_to_sync(run)()


def test_registered_prompt_chat_retry_keeps_one_event_and_rerun_gets_another(
    monkeypatch,
    auth_client,
    prompt_call,
    chat_provider,
    scheduled_chats,
    prompt_chat_usage_stream,
):
    from ee.usage.schemas.event_types import BillingEventType

    accepted_ids = set()

    def publish(event):
        if event.event_type == BillingEventType.TEXT_CALL:
            accepted_ids.add(getattr(event, "event_id", None) or uuid4())
            prompt_chat_usage_stream.acknowledge(event)

    monkeypatch.setattr("ee.usage.services.emitter.emit", publish)

    worker_activity = next(
        registered
        for registered in get_temporal_activities(queue="tasks_l")
        if registered.__temporal_activity_definition.name
        == chat_tasks.run_single_prompt_chat.name
    )
    payload = _dispatch(scheduled_chats, prompt_call)
    first_run = "00000000-0000-4000-8000-000000000001"

    def lose_reply(_name, phase):
        if phase == "completed":
            assert accepted_ids, "No terminal event published before worker loss"
            raise WorkerLost("Worker lost before returning the activity result")

    with pytest.raises(WorkerLost, match="before returning the activity result"):
        _attempt(worker_activity, payload, first_run, on_heartbeat=lose_reply)

    prompt_call.refresh_from_db()
    assert prompt_call.status == CallExecution.CallStatus.COMPLETED
    messages = ChatMessageModel.objects.filter(call_execution=prompt_call)
    first_messages = set(messages.values_list("pk", flat=True))
    assert first_messages

    retry = _attempt(worker_activity, payload, first_run, attempt=2)
    assert retry["status"] == "completed"
    assert set(messages.values_list("pk", flat=True)) == first_messages
    assert len(accepted_ids) == 1, (
        "The original dispatch and its retry must share one receipt"
    )
    (first_event_id,) = accepted_ids

    response = auth_client.post(
        f"/simulate/test-executions/{prompt_call.test_execution_id}/rerun-calls/",
        {"rerun_type": "call_and_eval", "call_execution_ids": [str(prompt_call.id)]},
        format="json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["successful_reruns"] == [str(prompt_call.id)]
    rerun_payload = _dispatch(scheduled_chats, prompt_call)
    rerun = "00000000-0000-4000-8000-000000000002"

    assert _attempt(worker_activity, rerun_payload, rerun)["result"] is True
    assert len(accepted_ids - {first_event_id}) == 1
