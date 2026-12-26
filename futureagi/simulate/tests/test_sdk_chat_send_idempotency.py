"""Idempotency-Key handling, lease expiry, atomic rollback, and replay for SDK chat sends."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import CallExecution
from simulate.models import TestExecution as SimulationExecution
from simulate.models.chat_simulator import SDKPromptChatSend
from simulate.pydantic_schemas.chat import ChatMessage, ChatRole
from simulate.services import chat_sim
from simulate.services.call_rerun import clear_call_for_rerun
from simulate.services.chat_service_manager import ChatServiceManager
from simulate.services.types.chat import ChatProviderChoices, LLMUsage
from simulate.tasks import chat_sim as chat_tasks
from simulate.tests.test_eval_resolver_behavior import (  # noqa: F401 - fixtures
    agent_definition as agent_definition,
)
from simulate.tests.test_eval_resolver_behavior import (
    dataset_for_scenario as dataset_for_scenario,
)
from simulate.tests.test_eval_resolver_behavior import (
    scenario as scenario,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def sdk_chat_call(agent_definition, scenario, organization, workspace):
    from simulate.models import RunTest, SimulatorAgent

    sim_agent = SimulatorAgent.objects.create(
        name="SDK sim agent",
        prompt="Be a customer.",
        voice_provider="vapi",
        voice_name="marissa",
        model="gpt-4o",
        llm_temperature=0.7,
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="SDK chat idempotency test",
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        agent_definition=agent_definition,
        simulator_agent=sim_agent,
        organization=organization,
        workspace=workspace,
    )
    execution = SimulationExecution.objects.create(
        run_test=run_test,
        agent_definition=agent_definition,
        simulator_agent=sim_agent,
        status=SimulationExecution.ExecutionStatus.RUNNING,
    )
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.ONGOING,
        started_at=timezone.now(),
        call_metadata={"chat_session_id": "sdk-session-1"},
    )


@pytest.fixture
def sdk_client(
    auth_client, sdk_chat_call, monkeypatch, django_capture_on_commit_callbacks
):
    def respond(*, session_id, messages):
        assert session_id == "sdk-session-1"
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
    monkeypatch.setattr(chat_sim, "notify_simulation_update", Mock())

    def post(content="Hello", *, key=None, **extra):
        headers = {"Idempotency-Key": str(key)} if key is not None else {}
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(
                f"/simulate/call-executions/{sdk_chat_call.id}/chat/send-message/",
                {"messages": [{"role": "user", "content": content}], **extra},
                format="json",
                headers=headers,
            )

    return post, provider


def test_invalid_idempotency_key_rejected(sdk_client):
    post, provider = sdk_client
    for bad in ("not-a-uuid", str(uuid4()).upper(), "1" * 36):
        resp = post(key=bad)
        assert resp.status_code == 400
        assert "Idempotency-Key" in resp.json()["message"]
    assert provider.send_message.call_count == 0


def test_completed_send_replays_without_resending_or_rebilling(
    sdk_client, sdk_chat_call
):
    post, provider = sdk_client
    key = uuid4()

    first = post("Turn 1", key=key)
    assert first.status_code == 200
    assert provider.send_message.call_count == 1
    assert chat_tasks.store_chat_messages.apply_async.call_count == 1

    replay = post("Turn 1", key=key)
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert provider.send_message.call_count == 1
    assert chat_tasks.store_chat_messages.apply_async.call_count == 1

    conflict = post("Different content", key=key)
    assert conflict.status_code == 400
    assert "different request" in conflict.json()["message"]


def test_terminal_send_replays_even_after_call_finishes(sdk_client, sdk_chat_call):
    post, provider = sdk_client
    respond = provider.send_message.side_effect

    def terminal(**kwargs):
        res = respond(**kwargs)
        res.has_chat_ended = True
        res.ended_reason = "Done"
        return res

    provider.send_message.side_effect = terminal
    key = uuid4()
    first = post("Final turn", key=key)
    assert first.status_code == 200
    assert first.json()["result"]["chat_ended"] is True

    sdk_chat_call.refresh_from_db()
    assert sdk_chat_call.status == CallExecution.CallStatus.ANALYZING
    SimulationExecution.objects.filter(pk=sdk_chat_call.test_execution_id).update(
        status=SimulationExecution.ExecutionStatus.COMPLETED
    )
    CallExecution.objects.filter(pk=sdk_chat_call.id).update(
        status=CallExecution.CallStatus.COMPLETED
    )

    replay = post("Final turn", key=key)
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert provider.send_message.call_count == 1


def test_expired_remote_lease_returns_409_unknown_and_blocks_resend(
    sdk_client, sdk_chat_call
):
    post, provider = sdk_client
    key = uuid4()

    # Simulate process crash during complete_send (bypasses except Exception cleanup)
    class WorkerCrash(BaseException):
        pass

    orig_complete = chat_sim.complete_send
    chat_sim.complete_send = Mock(side_effect=WorkerCrash("lost worker"))
    try:
        with pytest.raises(WorkerCrash):
            post("Remote message", key=key)
    finally:
        chat_sim.complete_send = orig_complete

    assert provider.send_message.call_count == 1
    row = SDKPromptChatSend.objects.get(call_execution=sdk_chat_call)
    assert row.response is None

    in_progress = post("Remote message", key=key)
    assert in_progress.status_code == 400
    assert "still in progress" in in_progress.json()["message"]

    row.lease_expires_at = timezone.now() - timedelta(seconds=1)
    row.save(update_fields=["lease_expires_at"])

    unknown = post("Remote message", key=key)
    assert unknown.status_code == 409
    assert unknown.json()["code"] == "send_outcome_unknown"
    assert provider.send_message.call_count == 1

    # New Idempotency-Key succeeds
    fresh = post("Next message", key=uuid4())
    assert fresh.status_code == 200
    assert provider.send_message.call_count == 2


def test_native_atomic_send_rolls_back_and_allows_retry_after_lease_expiry(
    auth_client, sdk_chat_call, organization, workspace, monkeypatch
):
    from simulate.models import ChatSimulatorAssistant, ChatSimulatorSession

    assistant = ChatSimulatorAssistant.objects.create(
        name="Native sim",
        system_prompt="Help user",
        model="gpt-4o-mini",
        organization=organization,
        workspace=workspace,
    )
    session = ChatSimulatorSession.objects.create(
        assistant=assistant,
        call_execution=sdk_chat_call,
        messages=[],
        organization=organization,
        workspace=workspace,
    )
    sdk_chat_call.call_metadata["chat_session_id"] = str(session.pk)
    sdk_chat_call.save(update_fields=["call_metadata"])

    manager = ChatServiceManager(
        provider=ChatProviderChoices.FUTUREAGI,
        organization_id=str(organization.pk),
        workspace_id=str(workspace.pk),
    )
    monkeypatch.setattr(chat_sim, "_get_chat_service", lambda *args: manager)
    llm = Mock(
        return_value={
            "content": "Atomic reply",
            "usage": LLMUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        }
    )
    monkeypatch.setattr(manager.engine, "_call_llm", llm)
    monkeypatch.setattr(chat_tasks.store_chat_messages, "apply_async", Mock())

    class CrashAfterProvider(BaseException):
        pass

    orig_complete = chat_sim.complete_send
    monkeypatch.setattr(
        chat_sim, "complete_send", Mock(side_effect=CrashAfterProvider("crash"))
    )
    key = uuid4()
    with pytest.raises(CrashAfterProvider):
        auth_client.post(
            f"/simulate/call-executions/{sdk_chat_call.id}/chat/send-message/",
            {"messages": [{"role": "user", "content": "Native hi"}]},
            format="json",
            headers={"Idempotency-Key": str(key)},
        )

    session.refresh_from_db()
    assert session.messages == []
    assert session.total_tokens == 0

    monkeypatch.setattr(chat_sim, "complete_send", orig_complete)
    row = SDKPromptChatSend.objects.get(call_execution=sdk_chat_call)
    SDKPromptChatSend.objects.filter(pk=row.pk).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1)
    )

    retried = auth_client.post(
        f"/simulate/call-executions/{sdk_chat_call.id}/chat/send-message/",
        {"messages": [{"role": "user", "content": "Native hi"}]},
        format="json",
        headers={"Idempotency-Key": str(key)},
    )
    assert retried.status_code == 200
    assert llm.call_count == 2
    session.refresh_from_db()
    assert len(session.messages) == 2
    assert session.total_tokens == 15


def test_clear_call_for_rerun_removes_sdk_prompt_chat_sends(sdk_client, sdk_chat_call):
    post, _ = sdk_client
    assert post("Before rerun", key=uuid4()).status_code == 200
    assert SDKPromptChatSend.objects.filter(call_execution=sdk_chat_call).count() == 1

    clear_call_for_rerun(sdk_chat_call, clear_metadata=False)
    assert SDKPromptChatSend.objects.filter(call_execution=sdk_chat_call).count() == 0
