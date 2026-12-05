import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from simulate.models import AgentDefinition, CallExecution, RunTest, Scenarios
from simulate.models.chat_message import ChatMessageModel
from simulate.models.test_execution import (
    EvalExplanationSummaryStatus,
    TestExecution as SimulationTestExecution,
)
from simulate.pydantic_schemas.chat import ChatMessage, ChatRole
from simulate.services.alk_simulate_ingestion import FINISHED_CALL_WRITE_REFUSAL
from simulate.services.types.chat import (
    CreateAssistantResult,
    CreateSessionResult,
    GetSessionResult,
    SendMessageResult,
)
from simulate.views.chat_simulation import CHAT_START_CLAIM_TIMEOUT


def _create_text_call_execution(organization, workspace):
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"Scoped Chat Agent {workspace.id}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for scoped call execution action tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"Scoped Scenario {workspace.id}",
        description="Scenario for scoped call execution action tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"Scoped Run {workspace.id}",
        description="Run for scoped call execution action tests",
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent_definition,
    )
    call_execution = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    return call_execution


def _set_run_running(call_execution):
    """Put the call's run back in RUNNING, so an initiate may start it."""
    run = call_execution.test_execution
    run.status = SimulationTestExecution.ExecutionStatus.RUNNING
    run.save(update_fields=["status"])


def _store_chat_message(call_execution, at):
    """A chat message of the call, with ``created_at`` rewritten to ``at``."""
    run_test = call_execution.test_execution.run_test
    message = ChatMessageModel.objects.create(
        call_execution=call_execution,
        role=ChatMessageModel.RoleChoices.USER,
        messages=["Hello"],
        organization=run_test.organization,
        workspace=run_test.workspace,
        session_id="earlier-session",
        tokens=1,
    )
    ChatMessageModel.objects.filter(id=message.id).update(created_at=at)


def _post_initiate(auth_client, call_execution):
    return auth_client.post(
        f"/simulate/call-executions/{call_execution.id}/chat/send-message/",
        {"initiate_chat": True, "messages": []},
        format="json",
    )


def _set_unstarted_sdk_call(call_execution):
    """Make the call an SDK chat that was never started."""
    CallExecution.objects.filter(id=call_execution.id).update(
        status=CallExecution.CallStatus.PENDING,
        started_at=None,
        completed_at=None,
        ended_reason=None,
        ended_at=None,
        call_metadata={"system_prompt": "You are a customer."},
    )
    call_execution.refresh_from_db()


def _set_ongoing_call(call_execution):
    """Make the call a started chat that is still running."""
    CallExecution.objects.filter(id=call_execution.id).update(
        status=CallExecution.CallStatus.ONGOING,
        started_at=timezone.now(),
        completed_at=None,
        ended_reason=None,
        ended_at=None,
        call_metadata={"chat_session_id": "session-scope-1"},
    )
    call_execution.refresh_from_db()


def _chat_service(create_session):
    """A simulator chat service whose create_session runs ``create_session``."""
    service = MagicMock()
    service.provider.value = "langgraph"
    service.create_assistant.return_value = CreateAssistantResult(
        success=True, assistant_id="asst-scope-1"
    )
    service.create_session.side_effect = create_session
    return service


@contextmanager
def _stub_chat_provider(service):
    """initiate_chat's chat service, balance check, first message and
    notices, stood in."""
    with (
        patch("simulate.services.chat_sim.ChatServiceManager", return_value=service),
        patch(
            "simulate.services.test_executor.TestExecutor._check_call_balance",
            return_value=(True, 100.0, 10.0, None),
        ),
        patch(
            "simulate.services.chat_sim.get_chat_initial_message",
            return_value=("Hi!", "default_hi"),
        ),
        patch("simulate.services.chat_sim.notify_simulation_update"),
    ):
        yield


@pytest.fixture
def text_call_execution(db, organization, workspace):
    return _create_text_call_execution(organization, workspace)


@pytest.fixture
def other_workspace_text_call_execution(db, organization, user):
    other_workspace = Workspace.objects.create(
        name="Other scoped simulation workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return _create_text_call_execution(organization, other_workspace)


@pytest.mark.integration
@pytest.mark.api
class TestCallExecutionActionScope:
    def test_branch_analysis_post_without_scenario_graph_returns_404(
        self, auth_client, text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/call-executions/{text_call_execution.id}/branch-analysis/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "No scenario graph" in str(response.content)

    def test_branch_analysis_post_rejects_unknown_body_fields(
        self, auth_client, text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/call-executions/{text_call_execution.id}/branch-analysis/",
            {"legacy_extra": "should-not-be-accepted"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_branch_analysis_rejects_other_workspace_call_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        get_response = auth_client.get(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/branch-analysis/"
        )
        post_response = auth_client.post(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/branch-analysis/",
            {},
            format="json",
        )

        assert get_response.status_code == status.HTTP_404_NOT_FOUND
        assert post_response.status_code == status.HTTP_404_NOT_FOUND

    def test_chat_send_message_status_guard_for_accessible_completed_call(
        self, auth_client, text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/call-executions/{text_call_execution.id}/chat/send-message/",
            {
                "initiate_chat": False,
                "messages": [{"role": "user", "content": "hello"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert "has finished" in str(response.content)

    @pytest.mark.parametrize(
        "call_status",
        [
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.FAILED,
            CallExecution.CallStatus.CANCELLED,
            CallExecution.CallStatus.ANALYZING,
        ],
    )
    @pytest.mark.parametrize("initiate", [False, True])
    def test_chat_send_message_refuses_finished_call_in_running_run(
        self, auth_client, text_call_execution, call_status, initiate
    ):
        run = text_call_execution.test_execution
        run.status = SimulationTestExecution.ExecutionStatus.RUNNING
        run.save(update_fields=["status"])
        ended_at = timezone.now()
        # A chat that started: a FAILED one here is not a released first start.
        text_call_execution.started_at = ended_at - timedelta(minutes=1)
        text_call_execution.status = call_status
        text_call_execution.ended_reason = "finished earlier"
        text_call_execution.ended_at = ended_at
        text_call_execution.save(
            update_fields=["started_at", "status", "ended_reason", "ended_at"]
        )
        messages_before = ChatMessageModel.objects.filter(
            call_execution=text_call_execution
        ).count()

        response = auth_client.post(
            f"/simulate/call-executions/{text_call_execution.id}/chat/send-message/",
            {
                "initiate_chat": initiate,
                "messages": [{"role": "user", "content": "hello"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert FINISHED_CALL_WRITE_REFUSAL in str(response.content)
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == call_status
        assert text_call_execution.ended_reason == "finished earlier"
        assert text_call_execution.ended_at == ended_at
        assert (
            ChatMessageModel.objects.filter(call_execution=text_call_execution).count()
            == messages_before
        )

    def test_a_failed_first_initiate_that_released_its_claim_can_start_again(
        self, auth_client, text_call_execution
    ):
        run = text_call_execution.test_execution
        run.status = SimulationTestExecution.ExecutionStatus.RUNNING
        run.save(update_fields=["status"])
        text_call_execution.status = CallExecution.CallStatus.FAILED
        text_call_execution.started_at = None
        text_call_execution.save(update_fields=["status", "started_at"])
        assert not ChatMessageModel.objects.filter(
            call_execution=text_call_execution
        ).exists()

        url = f"/simulate/call-executions/{text_call_execution.id}/chat/send-message/"
        with patch(
            "simulate.views.chat_simulation.initiate_chat",
            side_effect=RuntimeError("provider down"),
        ) as initiate:
            response = auth_client.post(
                url, {"initiate_chat": True, "messages": []}, format="json"
            )

        # Not refused as finished: the start is attempted again.
        assert FINISHED_CALL_WRITE_REFUSAL not in str(response.content)
        initiate.assert_called_once()

    def test_a_failed_send_never_rewrites_a_call_that_has_finished(
        self, organization, workspace, text_call_execution
    ):
        from simulate.services.chat_sim import send_message_to_chat

        finished_at = timezone.now()
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=CallExecution.CallStatus.COMPLETED,
            ended_reason="finished earlier",
            ended_at=finished_at,
        )
        # The caller's copy still reads ONGOING: the call finished meanwhile.
        text_call_execution.status = CallExecution.CallStatus.ONGOING

        with patch(
            "simulate.services.chat_sim._get_chat_service",
            side_effect=RuntimeError("provider down"),
        ):
            with pytest.raises(Exception, match="provider down"):
                send_message_to_chat(
                    text_call_execution, organization, workspace, messages=[]
                )

        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.COMPLETED
        assert stored.ended_reason == "finished earlier"
        assert stored.ended_at == finished_at
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING

    def test_a_failed_send_still_fails_an_ongoing_call(
        self, organization, workspace, text_call_execution
    ):
        from simulate.services.chat_sim import send_message_to_chat

        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=CallExecution.CallStatus.ONGOING, ended_reason=None, ended_at=None
        )
        text_call_execution.refresh_from_db()

        with patch(
            "simulate.services.chat_sim._get_chat_service",
            side_effect=RuntimeError("provider down"),
        ):
            with pytest.raises(Exception, match="provider down"):
                send_message_to_chat(
                    text_call_execution, organization, workspace, messages=[]
                )

        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.FAILED
        assert "provider down" in (stored.ended_reason or "")
        assert stored.ended_at is not None
        assert text_call_execution.status == CallExecution.CallStatus.FAILED

    def test_a_failed_start_after_a_rerun_can_start_again(
        self, auth_client, text_call_execution
    ):
        # A rerun reset the call but kept the earlier attempt's messages; the
        # first initiate after it failed and released its claim.
        _set_run_running(text_call_execution)
        rerun_at = timezone.now() - timedelta(minutes=5)
        _store_chat_message(text_call_execution, rerun_at - timedelta(minutes=10))
        text_call_execution.reset_to_default()
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=CallExecution.CallStatus.FAILED,
            ended_reason="provider down",
            ended_at=rerun_at,
        )
        text_call_execution.refresh_from_db()
        assert text_call_execution.started_at is None
        assert text_call_execution.completed_at is None

        with patch(
            "simulate.views.chat_simulation.initiate_chat",
            return_value=[ChatMessage(role=ChatRole.USER, content="Hi!")],
        ) as initiate:
            response = _post_initiate(auth_client, text_call_execution)

        assert response.status_code == status.HTTP_200_OK, response.content
        initiate.assert_called_once()
        text_call_execution.refresh_from_db()
        assert text_call_execution.started_at is not None

    def test_a_sweep_closed_call_is_not_initiated_again(
        self, auth_client, text_call_execution
    ):
        from simulate.tasks.chat_sim import _fail_native_chats

        # The abandoned-chat sweep closes a call that never started: FAILED,
        # completed_at set, no started_at.
        _set_run_running(text_call_execution)
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=CallExecution.CallStatus.PENDING,
            started_at=None,
            completed_at=None,
            ended_reason=None,
            ended_at=None,
        )
        swept = _fail_native_chats(
            CallExecution.objects.filter(id=text_call_execution.id),
            "abandoned",
            timezone.now(),
        )
        assert len(swept) == 1
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == CallExecution.CallStatus.FAILED
        assert text_call_execution.started_at is None
        completed_at = text_call_execution.completed_at
        assert completed_at is not None

        with patch("simulate.views.chat_simulation.initiate_chat") as initiate:
            response = _post_initiate(auth_client, text_call_execution)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert FINISHED_CALL_WRITE_REFUSAL in str(response.content)
        initiate.assert_not_called()
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == CallExecution.CallStatus.FAILED
        assert text_call_execution.started_at is None
        assert text_call_execution.completed_at == completed_at

    def test_an_abandoned_claim_on_a_failed_call_can_start_again(
        self, auth_client, text_call_execution
    ):
        # The initiate failed and its claim release failed too: the claim
        # stands with no message under it, past the claim timeout.
        _set_run_running(text_call_execution)
        abandoned_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=CallExecution.CallStatus.FAILED,
            started_at=abandoned_at,
            completed_at=None,
            ended_reason="provider down",
            ended_at=abandoned_at,
        )

        with patch(
            "simulate.views.chat_simulation.initiate_chat",
            return_value=[ChatMessage(role=ChatRole.USER, content="Hi!")],
        ) as initiate:
            response = _post_initiate(auth_client, text_call_execution)

        assert response.status_code == status.HTTP_200_OK, response.content
        initiate.assert_called_once()
        text_call_execution.refresh_from_db()
        assert text_call_execution.started_at > abandoned_at

    @pytest.mark.parametrize(
        "call_status",
        [
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.FAILED,
            CallExecution.CallStatus.CANCELLED,
            CallExecution.CallStatus.ANALYZING,
        ],
    )
    def test_a_finished_call_that_ran_is_not_initiated_again(
        self, auth_client, text_call_execution, call_status
    ):
        # The chat ran: a message is stored since its start, which is older
        # than the claim timeout.
        _set_run_running(text_call_execution)
        started_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=5)
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=call_status,
            started_at=started_at,
            completed_at=None,
            ended_reason="finished earlier",
        )
        _store_chat_message(text_call_execution, started_at + timedelta(minutes=1))

        with patch("simulate.views.chat_simulation.initiate_chat") as initiate:
            response = _post_initiate(auth_client, text_call_execution)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert FINISHED_CALL_WRITE_REFUSAL in str(response.content)
        initiate.assert_not_called()
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == call_status
        assert text_call_execution.started_at == started_at
        assert text_call_execution.ended_reason == "finished earlier"

    @pytest.mark.parametrize(
        "call_status",
        [CallExecution.CallStatus.CANCELLED, CallExecution.CallStatus.COMPLETED],
    )
    def test_a_failed_prompt_turn_never_rewrites_a_call_that_has_finished(
        self, organization, workspace, text_call_execution, call_status
    ):
        from simulate.services.chat_sim import run_prompt_based_conversation

        finished_at = timezone.now()
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=call_status,
            ended_reason="finished earlier",
            ended_at=finished_at,
        )
        # The prompt worker's copy still reads ONGOING: the call finished
        # meanwhile, and its next turn's send fails.
        text_call_execution.status = CallExecution.CallStatus.ONGOING
        adapter = MagicMock()
        adapter.generate_response.return_value = {"content": "Hello", "usage": {}}

        with (
            patch(
                "simulate.services.prompt_based_agent_adapter."
                "create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch(
                "simulate.services.chat_sim._get_chat_service",
                side_effect=RuntimeError("provider down"),
            ),
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        adapter.generate_response.assert_called_once()
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == call_status
        assert stored.ended_reason == "finished earlier"
        assert stored.ended_at == finished_at
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING

    def test_a_failed_prompt_turn_still_fails_an_ongoing_call(
        self, organization, workspace, text_call_execution
    ):
        # The failure is in the send: send_message_to_chat's own except fails
        # the call. The caller's except alone is covered by the failed agent
        # turn tests below.
        from simulate.services.chat_sim import run_prompt_based_conversation

        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=CallExecution.CallStatus.ONGOING, ended_reason=None, ended_at=None
        )
        text_call_execution.refresh_from_db()
        adapter = MagicMock()
        adapter.generate_response.return_value = {"content": "Hello", "usage": {}}

        with (
            patch(
                "simulate.services.prompt_based_agent_adapter."
                "create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch(
                "simulate.services.chat_sim._get_chat_service",
                side_effect=RuntimeError("provider down"),
            ),
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.FAILED
        assert "provider down" in (stored.ended_reason or "")
        assert stored.ended_at is not None
        assert text_call_execution.status == CallExecution.CallStatus.FAILED

    def test_a_failed_agent_turn_fails_an_ongoing_prompt_call(
        self, organization, workspace, text_call_execution
    ):
        # The agent under test fails before any send: only the caller's
        # except can fail the call.
        from simulate.services.chat_sim import run_prompt_based_conversation

        _set_ongoing_call(text_call_execution)
        adapter = MagicMock()
        adapter.generate_response.side_effect = RuntimeError("adapter down")

        with patch(
            "simulate.services.prompt_based_agent_adapter."
            "create_adapter_from_run_test",
            return_value=adapter,
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.FAILED
        assert "adapter down" in (stored.ended_reason or "")
        assert stored.ended_at is not None
        assert text_call_execution.status == CallExecution.CallStatus.FAILED

    @pytest.mark.parametrize(
        "call_status",
        [CallExecution.CallStatus.CANCELLED, CallExecution.CallStatus.COMPLETED],
    )
    def test_a_failed_agent_turn_never_rewrites_a_finished_prompt_call(
        self, organization, workspace, text_call_execution, call_status
    ):
        from simulate.services.chat_sim import run_prompt_based_conversation

        finished_at = timezone.now()
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=call_status,
            ended_reason="finished earlier",
            ended_at=finished_at,
        )
        # The prompt worker's copy still reads ONGOING: the call finished
        # meanwhile, and the agent under test then fails before any send.
        text_call_execution.status = CallExecution.CallStatus.ONGOING
        adapter = MagicMock()
        adapter.generate_response.side_effect = RuntimeError("adapter down")

        with patch(
            "simulate.services.prompt_based_agent_adapter."
            "create_adapter_from_run_test",
            return_value=adapter,
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == call_status
        assert stored.ended_reason == "finished earlier"
        assert stored.ended_at == finished_at
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING

    def test_a_failed_finalize_still_fails_the_prompt_call(
        self, organization, workspace, text_call_execution
    ):
        # The loop exits into the finalize step, which writes ANALYZING and
        # then fails to dispatch the evals: the attempt's own ANALYZING is
        # not a finished call, so it is failed.
        from simulate.services.chat_sim import run_prompt_based_conversation

        _set_ongoing_call(text_call_execution)
        adapter = MagicMock()
        # An empty agent reply ends the loop.
        adapter.generate_response.return_value = {"content": "", "usage": {}}

        with (
            patch(
                "simulate.services.prompt_based_agent_adapter."
                "create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.utils.chat_simulation._aggregate_chat_metrics"),
            patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"),
            patch(
                "simulate.services.test_executor."
                "_run_simulate_evaluations_task.apply_async",
                side_effect=RuntimeError("evals down"),
            ),
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.FAILED
        assert "evals down" in (stored.ended_reason or "")
        assert stored.ended_at is not None
        assert text_call_execution.status == CallExecution.CallStatus.FAILED

    @pytest.mark.parametrize(
        "other_status",
        [CallExecution.CallStatus.ANALYZING, CallExecution.CallStatus.ONGOING],
    )
    def test_a_failed_prompt_attempt_never_fails_another_attempts_call(
        self, organization, workspace, text_call_execution, other_status
    ):
        # This attempt outran the run's time limit and stays live while a
        # retry of the run starts the call again (a new started_at). The
        # retry's chat ended (ANALYZING) or still runs; then this attempt's
        # agent turn fails. The failure is this attempt's only.
        from simulate.services.chat_sim import run_prompt_based_conversation

        _set_ongoing_call(text_call_execution)
        other_start = text_call_execution.started_at + timedelta(minutes=1)
        other_ended_at = other_start + timedelta(minutes=2)
        other_ended = other_status == CallExecution.CallStatus.ANALYZING
        other_fields = {
            "status": other_status,
            "started_at": other_start,
            "completed_at": other_ended_at if other_ended else None,
            "ended_reason": "customer-ended-chat" if other_ended else None,
            "ended_at": other_ended_at if other_ended else None,
        }

        def retry_takes_over_then_fail(*args, **kwargs):
            CallExecution.objects.filter(id=text_call_execution.id).update(
                **other_fields
            )
            raise RuntimeError("adapter down")

        adapter = MagicMock()
        adapter.generate_response.side_effect = retry_takes_over_then_fail

        with patch(
            "simulate.services.prompt_based_agent_adapter."
            "create_adapter_from_run_test",
            return_value=adapter,
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        stored = CallExecution.objects.get(id=text_call_execution.id)
        for name, value in other_fields.items():
            assert getattr(stored, name) == value, name
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING

    def test_a_prompt_attempt_stops_once_another_attempt_takes_the_call_over(
        self, organization, workspace, text_call_execution
    ):
        # While the simulator answers turn 1, a retry of the run (this
        # attempt outran its time limit) starts the call again, with its own
        # start and chat session. The reload after the turn picks that row
        # up: this attempt stops there. It never posts a turn into the
        # retry's session, and never ends, finalizes or fails its call.
        from simulate.services.chat_sim import run_prompt_based_conversation

        _set_ongoing_call(text_call_execution)
        retry_fields = {
            "status": CallExecution.CallStatus.ONGOING,
            "started_at": text_call_execution.started_at + timedelta(minutes=1),
            "completed_at": None,
            "ended_reason": None,
            "ended_at": None,
            "call_metadata": {"chat_session_id": "session-retry"},
        }

        def retry_takes_over_then_answer(**kwargs):
            CallExecution.objects.filter(id=text_call_execution.id).update(
                **retry_fields
            )
            return SendMessageResult(
                success=True,
                input_messages=[ChatMessage(role=ChatRole.USER, content="Hello")],
                output_messages=[
                    ChatMessage(role=ChatRole.ASSISTANT, content="I need help.")
                ],
                has_chat_ended=False,
            )

        adapter = MagicMock()
        adapter.generate_response.return_value = {"content": "Hello", "usage": {}}
        service = MagicMock()
        service.get_session.return_value = GetSessionResult(
            success=True, session_id="session-scope-1", messages=[]
        )
        service.send_message.side_effect = retry_takes_over_then_answer

        with (
            patch(
                "simulate.services.prompt_based_agent_adapter."
                "create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch("simulate.services.chat_sim._get_chat_service", return_value=service),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.tasks.chat_sim.store_chat_messages") as store,
            patch(
                "simulate.utils.chat_simulation._aggregate_chat_metrics"
            ) as aggregate,
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as charge,
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=2
            )

        assert completed is False
        adapter.generate_response.assert_called_once()
        service.send_message.assert_called_once()
        assert service.send_message.call_args.kwargs["session_id"] == "session-scope-1"
        sessions_read = [call.args[0] for call in service.get_session.call_args_list]
        assert sessions_read == ["session-scope-1"]
        # Only turn 1, this attempt's own, is stored.
        store.assert_called_once()
        stored = CallExecution.objects.get(id=text_call_execution.id)
        for name, value in retry_fields.items():
            assert getattr(stored, name) == value, name
        aggregate.assert_not_called()
        charge.assert_not_called()

    def test_a_prompt_attempt_whose_chat_end_is_refused_is_not_completed(
        self, organization, workspace, text_call_execution
    ):
        # The simulator ends the chat, but the call was cancelled while it
        # answered: the chat-ended write is refused, so the attempt is not a
        # completed one, although the simulator's flag says the chat ended.
        from simulate.services.chat_sim import run_prompt_based_conversation

        _set_ongoing_call(text_call_execution)

        def cancel_then_end_chat(**kwargs):
            CallExecution.objects.filter(id=text_call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED,
                ended_reason="cancelled by user",
            )
            return SendMessageResult(
                success=True,
                input_messages=[ChatMessage(role=ChatRole.USER, content="Bye")],
                output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")],
                has_chat_ended=True,
                ended_reason="customer-ended-chat",
            )

        adapter = MagicMock()
        adapter.generate_response.return_value = {"content": "Bye", "usage": {}}
        service = MagicMock()
        service.get_session.return_value = GetSessionResult(
            success=True, session_id="session-scope-1", messages=[]
        )
        service.send_message.side_effect = cancel_then_end_chat

        with (
            patch(
                "simulate.services.prompt_based_agent_adapter."
                "create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch("simulate.services.chat_sim._get_chat_service", return_value=service),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.tasks.chat_sim.store_chat_messages") as store,
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.CANCELLED
        assert stored.ended_reason == "cancelled by user"
        assert stored.completed_at is None
        # The turn is stored without the chat-ended completion.
        store.assert_called_once()
        assert store.call_args.args[5] is False

    def test_a_finalized_prompt_call_is_analyzing(
        self, organization, workspace, text_call_execution
    ):
        # The single attempt's loop exits into the finalize step: the call
        # goes to ANALYZING, is charged and its evals are dispatched.
        from simulate.services.chat_sim import run_prompt_based_conversation

        _set_ongoing_call(text_call_execution)
        adapter = MagicMock()
        # An empty agent reply ends the loop.
        adapter.generate_response.return_value = {"content": "", "usage": {}}

        with (
            patch(
                "simulate.services.prompt_based_agent_adapter."
                "create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.utils.chat_simulation._aggregate_chat_metrics"),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as charge,
            patch(
                "simulate.services.test_executor._run_simulate_evaluations_task"
            ) as evals,
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is True
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.ANALYZING
        assert stored.completed_at is not None
        assert stored.ended_at == stored.completed_at
        assert stored.duration_seconds is not None
        assert stored.call_metadata.get("eval_started") is True
        assert text_call_execution.status == CallExecution.CallStatus.ANALYZING
        charge.assert_called_once()
        evals.apply_async.assert_called_once()

    @pytest.mark.parametrize(
        "other_status, start_shift",
        [
            # A user cancel of this attempt's call.
            (CallExecution.CallStatus.CANCELLED, timedelta(0)),
            # A retry of the run that started the call again.
            (CallExecution.CallStatus.ONGOING, timedelta(minutes=1)),
        ],
    )
    def test_a_finalize_never_rewrites_a_call_that_moved_on_meanwhile(
        self, organization, workspace, text_call_execution, other_status, start_shift
    ):
        from simulate.services.chat_sim import run_prompt_based_conversation

        _set_ongoing_call(text_call_execution)
        cancelled = other_status == CallExecution.CallStatus.CANCELLED
        other_fields = {
            "status": other_status,
            "started_at": text_call_execution.started_at + start_shift,
            "completed_at": None,
            "ended_reason": "cancelled by user" if cancelled else None,
        }

        def move_on_then_end_loop(*args, **kwargs):
            # Lands just before the finalize step: an empty agent reply
            # ends the loop.
            CallExecution.objects.filter(id=text_call_execution.id).update(
                **other_fields
            )
            return {"content": "", "usage": {}}

        adapter = MagicMock()
        adapter.generate_response.side_effect = move_on_then_end_loop

        with (
            patch(
                "simulate.services.prompt_based_agent_adapter."
                "create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch(
                "simulate.utils.chat_simulation._aggregate_chat_metrics"
            ) as aggregate,
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as charge,
            patch(
                "simulate.services.test_executor._run_simulate_evaluations_task"
            ) as evals,
        ):
            completed = run_prompt_based_conversation(
                text_call_execution, organization, workspace, max_turns=1
            )

        assert completed is False
        stored = CallExecution.objects.get(id=text_call_execution.id)
        for name, value in other_fields.items():
            assert getattr(stored, name) == value, name
        assert stored.ended_at is None
        aggregate.assert_not_called()
        charge.assert_not_called()
        evals.apply_async.assert_not_called()

    def test_a_stale_chat_ended_send_never_ends_a_call_started_again(
        self, organization, workspace, text_call_execution
    ):
        from simulate.services.chat_sim import send_message_to_chat

        _set_ongoing_call(text_call_execution)
        new_start = text_call_execution.started_at + timedelta(minutes=1)

        def restart_then_end_chat(**kwargs):
            # While the simulator answers this send, a rerun resets the call
            # and a new initiate starts it again; then the answer ends the
            # chat this send belongs to.
            CallExecution.objects.filter(id=text_call_execution.id).update(
                status=CallExecution.CallStatus.ONGOING,
                started_at=new_start,
                completed_at=None,
                ended_reason=None,
                ended_at=None,
            )
            return SendMessageResult(
                success=True,
                input_messages=[ChatMessage(role=ChatRole.USER, content="Bye")],
                output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")],
                has_chat_ended=True,
                ended_reason="customer-ended-chat",
            )

        service = MagicMock()
        service.get_session.return_value = GetSessionResult(
            success=True, session_id="session-scope-1", messages=[]
        )
        service.send_message.side_effect = restart_then_end_chat

        with (
            patch("simulate.services.chat_sim._get_chat_service", return_value=service),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.tasks.chat_sim.store_chat_messages.apply_async") as store,
        ):
            result = send_message_to_chat(
                text_call_execution,
                organization,
                workspace,
                messages=[ChatMessage(role=ChatRole.USER, content="Bye")],
            )

        assert result["chat_ended"] is True
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.ONGOING
        assert stored.started_at == new_start
        assert stored.completed_at is None
        assert stored.ended_reason is None
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING
        # The turn is stored without the chat-ended completion.
        store.assert_called_once()
        assert store.call_args.kwargs["args"][5] is False

    def test_a_stale_failed_send_never_fails_a_call_started_again(
        self, organization, workspace, text_call_execution
    ):
        from simulate.services.chat_sim import send_message_to_chat

        _set_ongoing_call(text_call_execution)
        new_start = text_call_execution.started_at + timedelta(minutes=1)

        def restart_then_fail(*args, **kwargs):
            # A rerun resets the call and a new initiate starts it again;
            # then this older send fails.
            CallExecution.objects.filter(id=text_call_execution.id).update(
                status=CallExecution.CallStatus.ONGOING,
                started_at=new_start,
                completed_at=None,
                ended_reason=None,
                ended_at=None,
            )
            raise RuntimeError("provider down")

        with patch(
            "simulate.services.chat_sim._get_chat_service",
            side_effect=restart_then_fail,
        ):
            with pytest.raises(Exception, match="provider down"):
                send_message_to_chat(
                    text_call_execution, organization, workspace, messages=[]
                )

        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.ONGOING
        assert stored.started_at == new_start
        assert stored.ended_reason is None
        assert stored.ended_at is None
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING

    def test_a_chat_ended_send_never_ends_a_call_cancelled_meanwhile(
        self, organization, workspace, text_call_execution
    ):
        from simulate.services.chat_sim import send_message_to_chat

        _set_ongoing_call(text_call_execution)

        def cancel_then_end_chat(**kwargs):
            # A user cancel lands while the simulator answers, and the
            # answer ends the chat.
            CallExecution.objects.filter(id=text_call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED,
                ended_reason="cancelled by user",
            )
            return SendMessageResult(
                success=True,
                input_messages=[ChatMessage(role=ChatRole.USER, content="Bye")],
                output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")],
                has_chat_ended=True,
                ended_reason="customer-ended-chat",
            )

        service = MagicMock()
        service.get_session.return_value = GetSessionResult(
            success=True, session_id="session-scope-1", messages=[]
        )
        service.send_message.side_effect = cancel_then_end_chat

        with (
            patch("simulate.services.chat_sim._get_chat_service", return_value=service),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.tasks.chat_sim.notify_simulation_update"),
            patch(
                "simulate.tasks.chat_sim._calculate_tokens_from_messages",
                return_value=1,
            ),
            patch("simulate.tasks.chat_sim._aggregate_chat_metrics") as aggregate,
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as charge,
            patch("simulate.tasks.chat_sim._run_simulate_evaluations_task") as evals,
            patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat") as monitor,
            patch("tfc.temporal.drop_in.decorator.close_old_connections"),
        ):
            result = send_message_to_chat(
                text_call_execution,
                organization,
                workspace,
                messages=[ChatMessage(role=ChatRole.USER, content="Bye")],
                store_sync=True,
            )

        # The simulator did end the chat, so the caller is told so.
        assert result["chat_ended"] is True
        stored = CallExecution.objects.get(id=text_call_execution.id)
        assert stored.status == CallExecution.CallStatus.CANCELLED
        assert stored.ended_reason == "cancelled by user"
        assert stored.completed_at is None
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING
        aggregate.assert_not_called()
        charge.assert_not_called()
        evals.apply_async.assert_not_called()
        monitor.apply_async.assert_not_called()
        # The turn's messages are still stored.
        assert (
            ChatMessageModel.objects.filter(call_execution=text_call_execution).count()
            == 2
        )

    def test_a_call_cancelled_during_initiate_stays_cancelled(
        self, auth_client, text_call_execution
    ):
        _set_run_running(text_call_execution)
        _set_unstarted_sdk_call(text_call_execution)

        def cancel_then_open_session(**kwargs):
            # A user cancel lands while the provider creates the session.
            CallExecution.objects.filter(id=text_call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED,
                ended_reason="cancelled by user",
            )
            return CreateSessionResult(
                success=True, session_id="session-scope-1", messages=[]
            )

        with _stub_chat_provider(_chat_service(cancel_then_open_session)):
            response = _post_initiate(auth_client, text_call_execution)

        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == CallExecution.CallStatus.CANCELLED
        assert text_call_execution.ended_reason == "cancelled by user"
        assert text_call_execution.started_at is None
        assert "chat_session_id" not in (text_call_execution.call_metadata or {})
        assert not ChatMessageModel.objects.filter(
            call_execution=text_call_execution
        ).exists()

    def test_a_failed_initiate_never_rewrites_a_call_cancelled_meanwhile(
        self, auth_client, text_call_execution
    ):
        _set_run_running(text_call_execution)
        _set_unstarted_sdk_call(text_call_execution)

        def cancel_then_fail_session(**kwargs):
            # A user cancel lands while the provider fails to create the
            # session.
            CallExecution.objects.filter(id=text_call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED,
                ended_reason="cancelled by user",
            )
            return CreateSessionResult(success=False, error="provider down")

        service = _chat_service(cancel_then_fail_session)
        with _stub_chat_provider(service):
            response = _post_initiate(auth_client, text_call_execution)
            # The cancelled call is not left as a start that may be retried.
            retry = _post_initiate(auth_client, text_call_execution)

        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        assert retry.status_code == status.HTTP_409_CONFLICT, retry.content
        assert FINISHED_CALL_WRITE_REFUSAL in str(retry.content)
        service.create_assistant.assert_called_once()
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == CallExecution.CallStatus.CANCELLED
        assert text_call_execution.ended_reason == "cancelled by user"
        assert text_call_execution.ended_at is None
        assert text_call_execution.started_at is None

    def test_a_run_cancelled_during_initiate_stays_cancelled(
        self, auth_client, text_call_execution
    ):
        run = text_call_execution.test_execution
        run.status = SimulationTestExecution.ExecutionStatus.PENDING
        run.save(update_fields=["status"])
        _set_unstarted_sdk_call(text_call_execution)

        def cancel_run_then_open_session(**kwargs):
            # The run is cancelled while the provider creates the session.
            SimulationTestExecution.objects.filter(id=run.id).update(
                status=SimulationTestExecution.ExecutionStatus.CANCELLED
            )
            return CreateSessionResult(
                success=True, session_id="session-scope-1", messages=[]
            )

        with _stub_chat_provider(_chat_service(cancel_run_then_open_session)):
            response = _post_initiate(auth_client, text_call_execution)

        assert response.status_code == status.HTTP_200_OK, response.content
        run.refresh_from_db()
        assert run.status == SimulationTestExecution.ExecutionStatus.CANCELLED

    def test_a_first_initiate_that_really_fails_can_start_again(
        self, auth_client, text_call_execution
    ):
        # Only the provider is stood in: the first initiate claims the call,
        # initiate_chat itself fails it (the session cannot be created), and
        # the view's real release clears the claim. A second initiate is then
        # accepted and starts the chat.
        _set_run_running(text_call_execution)
        _set_unstarted_sdk_call(text_call_execution)
        sessions = []

        def fail_then_open_session(**kwargs):
            sessions.append(kwargs)
            if len(sessions) == 1:
                return CreateSessionResult(success=False, error="provider down")
            return CreateSessionResult(
                success=True, session_id="session-scope-2", messages=[]
            )

        service = _chat_service(fail_then_open_session)
        with _stub_chat_provider(service):
            failed = _post_initiate(auth_client, text_call_execution)
            text_call_execution.refresh_from_db()
            failed_status = text_call_execution.status
            failed_start = text_call_execution.started_at
            failed_reason = text_call_execution.ended_reason
            failed_ended_at = text_call_execution.ended_at
            retried = _post_initiate(auth_client, text_call_execution)

        assert (
            failed.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        ), failed.content
        assert failed_status == CallExecution.CallStatus.FAILED
        assert failed_start is None
        assert "provider down" in (failed_reason or "")
        assert failed_ended_at is not None
        assert retried.status_code == status.HTTP_200_OK, retried.content
        assert service.create_session.call_count == 2
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING
        assert text_call_execution.started_at is not None
        assert text_call_execution.completed_at is None
        # The failed start's reason and end time are not the new chat's.
        assert text_call_execution.ended_reason is None
        assert text_call_execution.ended_at is None
        assert (
            text_call_execution.call_metadata.get("chat_session_id")
            == "session-scope-2"
        )

    def test_a_call_a_sweep_closes_before_the_claim_is_not_claimed(
        self, auth_client, text_call_execution
    ):
        # An abandoned claim on a failed call reads as a start that may be
        # retried, but the abandoned-chat sweep closes the call (completed_at
        # set, status still FAILED) between that read and the claim. Only
        # the claim's completed_at term tells the two rows apart.
        _set_run_running(text_call_execution)
        abandoned_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=text_call_execution.id).update(
            status=CallExecution.CallStatus.FAILED,
            started_at=abandoned_at,
            completed_at=None,
            ended_reason="provider down",
            ended_at=abandoned_at,
        )
        swept_at = timezone.now()

        def sweep_then_find_no_messages(call_execution_id, start):
            # The guard's message read; the sweep lands right after it.
            CallExecution.objects.filter(id=call_execution_id).update(
                completed_at=swept_at, ended_reason="abandoned"
            )
            return False

        with (
            patch(
                "simulate.views.chat_simulation._has_messages_since",
                side_effect=sweep_then_find_no_messages,
            ) as message_read,
            patch("simulate.views.chat_simulation.initiate_chat") as initiate,
        ):
            response = _post_initiate(auth_client, text_call_execution)

        message_read.assert_called()
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        initiate.assert_not_called()
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == CallExecution.CallStatus.FAILED
        assert text_call_execution.started_at == abandoned_at
        assert text_call_execution.completed_at == swept_at
        assert text_call_execution.ended_reason == "abandoned"

    def test_chat_send_message_still_accepts_ongoing_call(
        self, auth_client, text_call_execution
    ):
        run = text_call_execution.test_execution
        run.status = SimulationTestExecution.ExecutionStatus.RUNNING
        run.save(update_fields=["status"])
        text_call_execution.status = CallExecution.CallStatus.ONGOING
        text_call_execution.save(update_fields=["status"])

        with patch(
            "simulate.views.chat_simulation.send_message_to_chat",
            return_value={
                "input_message": [{"role": "user", "content": "hello"}],
                "output_message": [{"role": "assistant", "content": "hi"}],
                "message_history": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": "hi"},
                ],
                "chat_ended": False,
            },
        ) as mock_send:
            response = auth_client.post(
                f"/simulate/call-executions/{text_call_execution.id}/chat/send-message/",
                {
                    "initiate_chat": False,
                    "messages": [{"role": "user", "content": "hello"}],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        mock_send.assert_called_once()
        text_call_execution.refresh_from_db()
        assert text_call_execution.status == CallExecution.CallStatus.ONGOING

    def test_chat_send_message_rejects_other_workspace_call_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/chat/send-message/",
            {
                "initiate_chat": False,
                "messages": [{"role": "user", "content": "hello"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Call execution not found" in str(response.content)

    def test_test_execution_delete_soft_deletes_child_call_execution(
        self, auth_client, text_call_execution
    ):
        response = auth_client.delete(
            f"/simulate/test-executions/{text_call_execution.test_execution_id}/delete/"
        )

        text_call_execution.refresh_from_db()
        text_call_execution.test_execution.refresh_from_db()

        assert response.status_code == status.HTTP_200_OK
        assert text_call_execution.test_execution.deleted is True
        assert text_call_execution.deleted is True
        assert text_call_execution.deleted_at is not None

    def test_test_execution_delete_rejects_other_workspace_test_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.delete(
            f"/simulate/test-executions/{other_workspace_text_call_execution.test_execution_id}/delete/"
        )

        other_workspace_text_call_execution.refresh_from_db()
        other_workspace_text_call_execution.test_execution.refresh_from_db()

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert other_workspace_text_call_execution.test_execution.deleted is False
        assert other_workspace_text_call_execution.deleted is False

    def test_call_execution_delete_rejects_other_workspace_call_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.delete(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/delete/"
        )

        other_workspace_text_call_execution.refresh_from_db()

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert other_workspace_text_call_execution.deleted is False

    def test_call_execution_delete_soft_deletes_and_stamps_deleted_at(
        self, auth_client, text_call_execution
    ):
        response = auth_client.delete(
            f"/simulate/call-executions/{text_call_execution.id}/delete/"
        )

        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_204_NO_CONTENT,
        ), response.content
        text_call_execution.refresh_from_db()
        assert text_call_execution.deleted is True
        assert text_call_execution.deleted_at is not None

    def test_call_execution_delete_not_found_returns_404(self, auth_client):
        response = auth_client.delete(
            f"/simulate/call-executions/{uuid.uuid4()}/delete/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_call_execution_delete_unauthenticated_returns_401(
        self, api_client, text_call_execution
    ):
        response = api_client.delete(
            f"/simulate/call-executions/{text_call_execution.id}/delete/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        text_call_execution.refresh_from_db()
        assert text_call_execution.deleted is False

    @patch("simulate.views.run_test.TestExecutor")
    def test_run_test_execute_rejects_other_workspace_run_test(
        self, mock_test_executor, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/run-tests/{other_workspace_text_call_execution.test_execution.run_test_id}/execute/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_test_executor.assert_not_called()

    @patch("simulate.views.run_test.run_eval_summary_task.apply_async")
    def test_eval_summary_refresh_rejects_other_workspace_test_execution(
        self, mock_apply_async, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/test-executions/{other_workspace_text_call_execution.test_execution_id}/eval-explanation-summary/refresh/",
            {},
            format="json",
        )

        other_workspace_text_call_execution.test_execution.refresh_from_db()

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert (
            other_workspace_text_call_execution.test_execution.eval_explanation_summary_status
            == EvalExplanationSummaryStatus.PENDING
        )
        mock_apply_async.assert_not_called()

    @patch("simulate.views.run_test.create_optimiser_run_for_test_execution")
    @patch("simulate.views.run_test.get_or_create_optimiser_for_test_execution")
    def test_optimiser_refresh_rejects_other_workspace_test_execution(
        self,
        mock_get_or_create_optimiser,
        mock_create_optimiser_run,
        auth_client,
        other_workspace_text_call_execution,
    ):
        response = auth_client.post(
            f"/simulate/test-executions/{other_workspace_text_call_execution.test_execution_id}/optimiser-analysis/refresh/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_get_or_create_optimiser.assert_not_called()
        mock_create_optimiser_run.assert_not_called()

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_call_rerun_rejects_other_workspace_test_execution(
        self, mock_rerun, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/test-executions/{other_workspace_text_call_execution.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_rerun.assert_not_called()

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_test_execution_rerun_rejects_other_workspace_run_test(
        self, mock_rerun, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/run-tests/{other_workspace_text_call_execution.test_execution.run_test_id}/rerun-test-executions/",
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_rerun.assert_not_called()

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_rejects_other_workspace_run_test(
        self, mock_apply_async, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.post(
            f"/simulate/run-tests/{other_workspace_text_call_execution.test_execution.run_test_id}/run-new-evals/",
            {
                "select_all": True,
                "eval_config_ids": [str(uuid.uuid4())],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_apply_async.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestCallExecutionErrorLocalizerTasks:
    def test_error_localizer_tasks_returns_serialized_task_for_own_call_execution(
        self, auth_client, organization, workspace, text_call_execution
    ):
        eval_config_id = str(uuid.uuid4())
        task = ErrorLocalizerTask.objects.create(
            source=ErrorLocalizerSource.SIMULATE,
            status=ErrorLocalizerStatus.COMPLETED,
            input_data={"question": "hi"},
            input_keys=["question"],
            input_types={"question": "text"},
            eval_result={"score": 0.9},
            eval_explanation={"reason": "ok"},
            rule_prompt="be helpful",
            error_analysis={"root_cause": "prompt too vague"},
            selected_input_key="question",
            organization=organization,
            workspace=workspace,
            metadata={
                "call_execution_id": str(text_call_execution.id),
                "eval_config_id": eval_config_id,
            },
        )

        response = auth_client.get(
            f"/simulate/call-executions/{text_call_execution.id}/error-localizer-tasks/"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["call_execution_id"] == str(text_call_execution.id)
        assert response.data["total_tasks"] == 1
        tasks = response.data["error_localizer_tasks"]
        assert len(tasks) == 1
        payload = tasks[0]
        assert payload["task_id"] == str(task.id)
        assert payload["eval_config_id"] == eval_config_id
        assert payload["status"] == "completed"
        assert payload["selected_input_key"] == "question"
        assert payload["input_keys"] == ["question"]
        assert payload["error_analysis"] == {"root_cause": "prompt too vague"}

    def test_error_localizer_tasks_requires_authentication(
        self, api_client, text_call_execution
    ):
        response = api_client.get(
            f"/simulate/call-executions/{text_call_execution.id}/error-localizer-tasks/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        assert "call_execution_id" not in getattr(response, "data", {}) or (
            response.data.get("call_execution_id") is None
        )

    def test_error_localizer_tasks_returns_404_for_unknown_call_execution(
        self, auth_client
    ):
        response = auth_client.get(
            f"/simulate/call-executions/{uuid.uuid4()}/error-localizer-tasks/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Call execution not found" in str(response.content)

    def test_error_localizer_tasks_rejects_other_workspace_call_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.get(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/error-localizer-tasks/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Call execution not found" in str(response.content)


@pytest.mark.integration
@pytest.mark.api
class TestCallExecutionCrossWorkspaceReadWrite:
    def test_patch_rejects_other_workspace_call_execution_and_leaves_status_unchanged(
        self, auth_client, other_workspace_text_call_execution
    ):
        original_status = other_workspace_text_call_execution.status
        original_ended_reason = other_workspace_text_call_execution.ended_reason

        response = auth_client.patch(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/",
            {"status": CallExecution.CallStatus.FAILED.value},
            format="json",
        )

        other_workspace_text_call_execution.refresh_from_db()

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert other_workspace_text_call_execution.status == original_status
        assert other_workspace_text_call_execution.ended_reason == original_ended_reason

    def test_detail_get_rejects_other_workspace_call_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.get(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Call execution not found" in str(response.content)

    def test_transcripts_get_rejects_other_workspace_call_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.get(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/transcripts/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Call execution not found" in str(response.content)

    def test_logs_get_rejects_other_workspace_call_execution(
        self, auth_client, other_workspace_text_call_execution
    ):
        response = auth_client.get(
            f"/simulate/call-executions/{other_workspace_text_call_execution.id}/logs/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Call execution not found" in str(response.content)


@pytest.mark.integration
@pytest.mark.api
class TestCallExecutionPatchStatus:
    def test_patch_status_to_failed_persists_ended_at_and_generic_reason(
        self, auth_client, text_call_execution
    ):
        text_call_execution.status = CallExecution.CallStatus.ONGOING
        text_call_execution.ended_at = None
        text_call_execution.ended_reason = None
        text_call_execution.save(update_fields=["status", "ended_at", "ended_reason"])

        response = auth_client.patch(
            f"/simulate/call-executions/{text_call_execution.id}/",
            {"status": CallExecution.CallStatus.FAILED.value},
            format="json",
        )

        text_call_execution.refresh_from_db()

        assert response.status_code == status.HTTP_200_OK, response.content
        assert text_call_execution.status == CallExecution.CallStatus.FAILED
        assert text_call_execution.ended_at is not None
        assert text_call_execution.ended_reason == "Error processing simulation"

    def test_patch_status_to_cancelled_persists_ended_reason_from_body(
        self, auth_client, text_call_execution
    ):
        text_call_execution.status = CallExecution.CallStatus.ONGOING
        text_call_execution.ended_at = None
        text_call_execution.ended_reason = None
        text_call_execution.save(update_fields=["status", "ended_at", "ended_reason"])

        response = auth_client.patch(
            f"/simulate/call-executions/{text_call_execution.id}/",
            {
                "status": CallExecution.CallStatus.CANCELLED.value,
                "ended_reason": "user cancelled",
            },
            format="json",
        )

        text_call_execution.refresh_from_db()

        assert response.status_code == status.HTTP_200_OK, response.content
        assert text_call_execution.status == CallExecution.CallStatus.CANCELLED
        assert text_call_execution.ended_reason == "user cancelled"

    def test_patch_status_to_completed_preserves_optional_error_reason(
        self, auth_client, text_call_execution
    ):
        text_call_execution.status = CallExecution.CallStatus.ONGOING
        text_call_execution.ended_at = None
        text_call_execution.ended_reason = None
        text_call_execution.save(update_fields=["status", "ended_at", "ended_reason"])

        response = auth_client.patch(
            f"/simulate/call-executions/{text_call_execution.id}/",
            {
                "status": CallExecution.CallStatus.COMPLETED.value,
                "ended_reason": "partial failure",
            },
            format="json",
        )

        text_call_execution.refresh_from_db()

        assert response.status_code == status.HTTP_200_OK, response.content
        assert text_call_execution.status == CallExecution.CallStatus.COMPLETED
        assert text_call_execution.ended_reason == "partial failure"


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionColumnOrderPatch:
    def test_column_order_patch_persists_new_order(
        self, auth_client, text_call_execution
    ):
        original_order = [
            {"id": "status", "column_name": "Status", "visible": True},
            {"id": "latency", "column_name": "Latency", "visible": True},
        ]
        test_execution = text_call_execution.test_execution
        test_execution.execution_metadata = {"column_order": original_order}
        test_execution.save(update_fields=["execution_metadata"])

        new_order = [
            {"id": "latency", "column_name": "Latency", "visible": True},
            {"id": "status", "column_name": "Status", "visible": False},
        ]
        response = auth_client.put(
            f"/simulate/test-executions/{test_execution.id}/column-order/",
            {"column_order": new_order},
            format="json",
        )

        test_execution.refresh_from_db()

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data["column_order"] == new_order
        assert test_execution.execution_metadata["column_order"] == new_order

    def test_column_order_patch_other_workspace_returns_404(
        self, auth_client, other_workspace_text_call_execution
    ):
        original_order = [
            {"id": "status", "column_name": "Status", "visible": True},
        ]
        test_execution = other_workspace_text_call_execution.test_execution
        test_execution.execution_metadata = {"column_order": original_order}
        test_execution.save(update_fields=["execution_metadata"])

        new_order = [
            {"id": "latency", "column_name": "Latency", "visible": False},
        ]
        response = auth_client.put(
            f"/simulate/test-executions/{test_execution.id}/column-order/",
            {"column_order": new_order},
            format="json",
        )

        test_execution.refresh_from_db()

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert test_execution.execution_metadata["column_order"] == original_order


@pytest.mark.integration
@pytest.mark.api
class TestCallExecutionDetailBody:
    def test_get_call_execution_detail_returns_expected_body_keys(
        self, auth_client, text_call_execution
    ):
        text_call_execution.status = CallExecution.CallStatus.COMPLETED
        text_call_execution.phone_number = "+15555550101"
        text_call_execution.customer_number = "+15555550101"
        text_call_execution.provider_call_data = {
            "vapi": {
                "call_id": "vapi-123",
                "recording": {"combined": "https://example.com/rec.wav"},
            }
        }
        text_call_execution.call_metadata = {"channel": "text"}
        text_call_execution.eval_outputs = {str(uuid.uuid4()): {"score": 0.9}}
        text_call_execution.save(
            update_fields=[
                "status",
                "phone_number",
                "customer_number",
                "provider_call_data",
                "call_metadata",
                "eval_outputs",
            ]
        )

        response = auth_client.get(
            f"/simulate/call-executions/{text_call_execution.id}/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.data
        for key in (
            "id",
            "status",
            "scenario_id",
            "phone_number",
            "recordings",
            "transcript",
            "eval_outputs",
        ):
            assert key in body, f"missing key {key} in response body"
        assert body["id"] == str(text_call_execution.id)
        assert body["status"] == CallExecution.CallStatus.COMPLETED
        assert body["phone_number"] == "+15555550101"
        # TEXT simulation call type: recordings intentionally empty (chat has no audio).
        assert body["recordings"] == {}
        assert isinstance(body["transcript"], list)
