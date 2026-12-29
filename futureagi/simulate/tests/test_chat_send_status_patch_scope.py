"""
Regression tests for chat send-message ownership, call status PATCH transitions,
and reserved call_metadata filtering on native result storage.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from rest_framework import status

from simulate.models import (
    CallExecution,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import CreateCallExecution
from simulate.services.alk_simulate_ingestion import (
    HOSTED_HARNESS_RESULT_SINK,
    HOSTED_RUNNER_RESULT_SINK,
    RESULT_SINK_KEY,
    SDK_RESULT_SINK,
)
from simulate.services.test_executor import TestExecutor


@pytest.fixture
def chat_call_fixture(db, organization, workspace):
    agent_def = AgentDefinition.objects.create(
        agent_name="Chat Scope Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567890",
        inbound=True,
        description="Test chat agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name="Chat Scope Sim",
        prompt="Test prompt",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
    )
    scenario = Scenarios.objects.create(
        name="Chat Scope Scenario",
        description="Test chat scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_def,
        simulator_agent=sim_agent,
    )
    run_test = RunTest.objects.create(
        name="Chat Scope Run",
        description="Test run for chat simulation",
        organization=organization,
        workspace=workspace,
        agent_definition=agent_def,
        simulator_agent=sim_agent,
    )
    run_test.scenarios.add(scenario)
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent_def,
        execution_metadata={RESULT_SINK_KEY: SDK_RESULT_SINK},
    )
    call_exec = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={RESULT_SINK_KEY: SDK_RESULT_SINK},
    )
    return SimpleNamespace(
        run_test=run_test,
        test_execution=test_exec,
        call_execution=call_exec,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestChatSendPlatformOwnership:
    @pytest.mark.parametrize(
        "marker_kind",
        ["execution_hosted_harness", "call_hosted_runner", "create_call_row"],
    )
    def test_initiate_chat_refuses_platform_owned_calls_with_404(
        self, auth_client, chat_call_fixture, marker_kind
    ):
        call_exec = chat_call_fixture.call_execution
        test_exec = chat_call_fixture.test_execution
        if marker_kind == "execution_hosted_harness":
            test_exec.execution_metadata = {RESULT_SINK_KEY: HOSTED_HARNESS_RESULT_SINK}
            test_exec.save(update_fields=["execution_metadata"])
        elif marker_kind == "call_hosted_runner":
            call_exec.call_metadata = {RESULT_SINK_KEY: HOSTED_RUNNER_RESULT_SINK}
            call_exec.save(update_fields=["call_metadata"])
        else:
            CreateCallExecution.objects.create(
                phone_number_id="pn-1",
                to_number="+15550000001",
                system_prompt="system",
                metadata={},
                voice_settings={},
                call_execution=call_exec,
                status=CreateCallExecution.CallStatus.PENDING,
            )

        with patch("simulate.views.chat_simulation.initiate_chat") as mock_init:
            response = auth_client.post(
                f"/simulate/call-executions/{call_exec.id}/chat/send-message/",
                {"initiate_chat": True},
                format="json",
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_init.assert_not_called()

    def test_send_message_refuses_platform_owned_call_with_404(
        self, auth_client, chat_call_fixture
    ):
        call_exec = chat_call_fixture.call_execution
        call_exec.status = CallExecution.CallStatus.ONGOING
        call_exec.call_metadata = {RESULT_SINK_KEY: HOSTED_HARNESS_RESULT_SINK}
        call_exec.save(update_fields=["status", "call_metadata"])

        with patch("simulate.views.chat_simulation.send_message_to_chat") as mock_send:
            response = auth_client.post(
                f"/simulate/call-executions/{call_exec.id}/chat/send-message/",
                {
                    "initiate_chat": False,
                    "messages": [{"role": "user", "content": "Hello"}],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_send.assert_not_called()

    def test_send_message_allows_sdk_owned_call(self, auth_client, chat_call_fixture):
        call_exec = chat_call_fixture.call_execution
        call_exec.status = CallExecution.CallStatus.ONGOING
        call_exec.save(update_fields=["status"])

        fake_reply = {
            "input_message": [{"role": "user", "content": "Hello"}],
            "output_message": [{"role": "assistant", "content": "Hi there"}],
            "message_history": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there"},
            ],
            "chat_ended": False,
        }
        with patch(
            "simulate.views.chat_simulation.send_message_to_chat",
            return_value=fake_reply,
        ) as mock_send:
            response = auth_client.post(
                f"/simulate/call-executions/{call_exec.id}/chat/send-message/",
                {
                    "initiate_chat": False,
                    "messages": [{"role": "user", "content": "Hello"}],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        mock_send.assert_called_once()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestCallExecutionStatusPatchGuards:
    @pytest.mark.parametrize(
        "marker_kind",
        ["execution_hosted_harness", "call_hosted_runner", "create_call_row"],
    )
    def test_patch_refuses_platform_owned_call_with_404(
        self, auth_client, chat_call_fixture, marker_kind
    ):
        call_exec = chat_call_fixture.call_execution
        test_exec = chat_call_fixture.test_execution
        if marker_kind == "execution_hosted_harness":
            test_exec.execution_metadata = {RESULT_SINK_KEY: HOSTED_HARNESS_RESULT_SINK}
            test_exec.save(update_fields=["execution_metadata"])
        elif marker_kind == "call_hosted_runner":
            call_exec.call_metadata = {RESULT_SINK_KEY: HOSTED_RUNNER_RESULT_SINK}
            call_exec.save(update_fields=["call_metadata"])
        else:
            CreateCallExecution.objects.create(
                phone_number_id="pn-2",
                to_number="+15550000002",
                system_prompt="system",
                metadata={},
                voice_settings={},
                call_execution=call_exec,
                status=CreateCallExecution.CallStatus.PENDING,
            )

        response = auth_client.patch(
            f"/simulate/call-executions/{call_exec.id}/",
            {"status": CallExecution.CallStatus.CANCELLED},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        call_exec.refresh_from_db()
        assert call_exec.status == CallExecution.CallStatus.PENDING

    @pytest.mark.parametrize(
        "disallowed_status",
        [
            CallExecution.CallStatus.PENDING,
            CallExecution.CallStatus.ONGOING,
            CallExecution.CallStatus.ANALYZING,
            CallExecution.CallStatus.REGISTERED,
        ],
    )
    def test_patch_refuses_non_caller_settable_statuses(
        self, auth_client, chat_call_fixture, disallowed_status
    ):
        call_exec = chat_call_fixture.call_execution
        call_exec.status = CallExecution.CallStatus.ONGOING
        call_exec.save(update_fields=["status"])

        response = auth_client.patch(
            f"/simulate/call-executions/{call_exec.id}/",
            {"status": disallowed_status},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        call_exec.refresh_from_db()
        assert call_exec.status == CallExecution.CallStatus.ONGOING

    @pytest.mark.parametrize(
        "terminal_status",
        [
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.FAILED,
            CallExecution.CallStatus.CANCELLED,
            CallExecution.CallStatus.ANALYZING,
        ],
    )
    def test_patch_refuses_changing_terminal_call_status(
        self, auth_client, chat_call_fixture, terminal_status
    ):
        call_exec = chat_call_fixture.call_execution
        call_exec.status = terminal_status
        call_exec.save(update_fields=["status"])

        response = auth_client.patch(
            f"/simulate/call-executions/{call_exec.id}/",
            {"status": CallExecution.CallStatus.CANCELLED},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        call_exec.refresh_from_db()
        assert call_exec.status == terminal_status

    @pytest.mark.parametrize(
        "target_status",
        [
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.FAILED,
            CallExecution.CallStatus.CANCELLED,
        ],
    )
    def test_patch_allows_caller_settable_status_on_open_sdk_call(
        self, auth_client, chat_call_fixture, target_status
    ):
        call_exec = chat_call_fixture.call_execution
        call_exec.status = CallExecution.CallStatus.ONGOING
        call_exec.save(update_fields=["status"])

        response = auth_client.patch(
            f"/simulate/call-executions/{call_exec.id}/",
            {"status": target_status},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        call_exec.refresh_from_db()
        assert call_exec.status == target_status
        assert call_exec.ended_at is not None


@contextmanager
def _row_locked_elsewhere(model, row_id):
    """Hold ``SELECT ... FOR UPDATE`` on one row from a second connection, while
    this connection gives up on any row lock it waits for after 2 seconds."""
    holder = connection.copy()
    try:
        holder.set_autocommit(False)
        with holder.cursor() as cursor:
            cursor.execute(
                f'SELECT 1 FROM "{model._meta.db_table}" WHERE id = %s FOR UPDATE',
                [row_id],
            )
            assert cursor.fetchone() is not None
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '2s'")
        yield
    finally:
        holder.rollback()
        holder.close()
        with connection.cursor() as cursor:
            cursor.execute("RESET lock_timeout")


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
class TestCallWritesDoNotWaitOnRunRows:
    """A status update or a send locks only the call row, so it never waits on
    work holding the call's run or execution row (issue #7285)."""

    @pytest.fixture(autouse=True)
    def _postgres_only(self):
        if connection.vendor != "postgresql":
            pytest.skip("requires row locks and lock_timeout")

    @pytest.mark.parametrize("held", ["run_test", "test_execution"])
    def test_status_patch_does_not_wait_on_run_or_execution_lock(
        self, auth_client, chat_call_fixture, held
    ):
        call_exec = chat_call_fixture.call_execution
        call_exec.status = CallExecution.CallStatus.ONGOING
        call_exec.save(update_fields=["status"])
        row = getattr(chat_call_fixture, held)

        with _row_locked_elsewhere(type(row), row.id):
            response = auth_client.patch(
                f"/simulate/call-executions/{call_exec.id}/",
                {"status": CallExecution.CallStatus.COMPLETED},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        call_exec.refresh_from_db()
        assert call_exec.status == CallExecution.CallStatus.COMPLETED

    @pytest.mark.parametrize("held", ["run_test", "test_execution"])
    def test_send_message_does_not_wait_on_run_or_execution_lock(
        self, auth_client, chat_call_fixture, held
    ):
        call_exec = chat_call_fixture.call_execution
        call_exec.status = CallExecution.CallStatus.ONGOING
        call_exec.save(update_fields=["status"])
        row = getattr(chat_call_fixture, held)
        fake_reply = {
            "input_message": [{"role": "user", "content": "Hello"}],
            "output_message": [{"role": "assistant", "content": "Hi there"}],
            "message_history": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there"},
            ],
            "chat_ended": False,
        }

        with (
            _row_locked_elsewhere(type(row), row.id),
            patch(
                "simulate.views.chat_simulation.send_message_to_chat",
                return_value=fake_reply,
            ) as mock_send,
        ):
            response = auth_client.post(
                f"/simulate/call-executions/{call_exec.id}/chat/send-message/",
                {
                    "initiate_chat": False,
                    "messages": [{"role": "user", "content": "Hello"}],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        mock_send.assert_called_once()


@pytest.mark.integration
@pytest.mark.django_db
class TestNativeResultReservedMetadataFilter:
    def test_provider_metadata_drops_reserved_control_keys(self, chat_call_fixture):
        call_exec = chat_call_fixture.call_execution
        call_exec.service_provider_call_id = "provider-call-1"
        call_exec.call_metadata = {
            "cost_deducted": True,
            RESULT_SINK_KEY: HOSTED_HARNESS_RESULT_SINK,
            "existing_key": "keep-me",
        }
        call_exec.save(update_fields=["service_provider_call_id", "call_metadata"])

        executor = TestExecutor(initialize_voice_service=False)
        provider_key = str(executor.system_voice_provider.value)
        fake_call_data = SimpleNamespace(
            status=CallExecution.CallStatus.COMPLETED,
            assistant_id=None,
            customer_phone_number=None,
            call_type=None,
            started_at=None,
            ended_at=None,
            recording_available=False,
            recording_url=None,
            raw_log={provider_key: {}},
            summary=None,
            ended_reason="assistant-ended-call",
            cost=0.0,
            cost_breakdown={},
            analysis_data={},
            transcript=None,
            transcript_available=True,
            duration_seconds=12,
            metadata={
                "cost_deducted": False,
                RESULT_SINK_KEY: SDK_RESULT_SINK,
                "eval_completed": True,
                "external_runner": "alk",
                "alk_batch_claimed": False,
                "safe_top_level": "kept",
                provider_key: {
                    "cost_deducted": False,
                    "eval_started": True,
                    "provider_region": "us-east",
                },
            },
        )
        fake_voice_service = MagicMock()
        fake_voice_service.system_voice_provider = executor.system_voice_provider
        fake_voice_service.get_call.return_value = fake_call_data
        executor.voice_service_manager = fake_voice_service

        with (
            patch("simulate.services.test_executor.close_old_connections"),
            patch.object(executor, "_fetch_and_store_transcript"),
        ):
            executor._store_complete_call_data(str(call_exec.id))

        call_exec.refresh_from_db()
        meta = call_exec.call_metadata
        assert meta["cost_deducted"] is True
        assert meta[RESULT_SINK_KEY] == HOSTED_HARNESS_RESULT_SINK
        assert "eval_completed" not in meta
        assert "external_runner" not in meta
        assert "alk_batch_claimed" not in meta
        assert "eval_started" not in meta
        assert meta["existing_key"] == "keep-me"
        assert meta["safe_top_level"] == "kept"
        assert meta["provider_region"] == "us-east"
        assert meta[provider_key] == {"provider_region": "us-east"}
