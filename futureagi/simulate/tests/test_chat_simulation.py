"""
Unit and integration tests for chat simulation utilities.

Tests cover:
- initiate_chat: Chat session initialization
- send_message_to_chat: Message sending and handling
- store_chat_messages: Message persistence and metrics
- monitor_test_execution_for_chat: Test execution status monitoring
- monitor_chat_test_executions: Batch monitoring of test executions
"""

import contextvars
import uuid
from datetime import UTC, datetime, timedelta
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

from accounts.models.organization import Organization
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecutionSnapshot,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    Scenarios,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import (
    CallExecution,
    EvalExplanationSummaryStatus,
    TestExecution,
)
from simulate.pydantic_schemas.chat import (
    ChatMessage,
    ChatRole,
)
from simulate.services.chat_sim import initiate_chat, send_message_to_chat
from simulate.services.test_executor import (
    TEXT_CALL_BILLED_TOKENS_KEY,
    text_call_usage_event_id,
)
from simulate.services.types.chat import (
    CreateAssistantResult,
    CreateSessionResult,
    GetSessionResult,
    LLMUsage,
    SendMessageResult,
)
from simulate.tasks.chat_sim import (
    CHAT_STORE_ATTEMPT_START_KEY,
    EMPTY_CHAT_RUN_GRACE,
    _attempt_start_from_metrics,
    chat_store_metrics,
    monitor_chat_test_executions,
    monitor_chat_timeout_call_executions,
    monitor_test_execution_for_chat,
    process_prompt_based_chat_simulations,
    run_single_prompt_chat,
    store_chat_messages,
)
from tfc.ee_loader import has_ee

# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def agent_definition(db, organization, workspace):
    """Create a test agent definition for chat (TEXT type)."""
    return AgentDefinition.objects.create(
        agent_name="Chat Support Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567890",
        inbound=True,
        description="Test chat agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    """Create a simulator agent for chat testing."""
    return SimulatorAgent.objects.create(
        name="Test Chat Simulator",
        prompt="You are a helpful customer service representative.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
    )


@pytest.fixture
def scenario(db, organization, workspace, agent_definition, simulator_agent):
    """Create a test scenario for chat simulation."""
    return Scenarios.objects.create(
        name="Chat Support Scenario",
        description="Test chat scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, simulator_agent, scenario):
    """Create a test run for chat simulation."""
    run_test = RunTest.objects.create(
        name="Chat Test Run",
        description="Test run for chat simulation",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return run_test


@pytest.fixture
def test_execution(db, run_test, agent_definition):
    """Create a test execution."""
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent_definition,
    )


@pytest.fixture
def call_execution(db, test_execution, scenario):
    """Create a call execution for chat simulation."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={},
    )


@pytest.fixture
def ongoing_call_execution(db, test_execution, scenario):
    """Create an ongoing call execution."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={
            "vapi_chat_session_id": "test-session-123",
            "simulation_assistant_id": "asst-123",
        },
        assistant_id="asst-123",
    )


# ============================================================================
# Tests for TestExecutionChatBatchView
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_chat_batch_creates_text_calls_without_voice_provider_config(
    auth_client,
    monkeypatch,
    agent_definition,
    simulator_agent,
    run_test,
    test_execution,
    scenario,
):
    """Chat batching should not require voice-provider credentials."""
    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    agent_version = agent_definition.create_version(
        description="Active text chat version",
        commit_message="Initial chat version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    run_test.agent_version = agent_version
    run_test.save(update_fields=["agent_version"])
    test_execution.agent_definition = agent_definition
    test_execution.agent_version = agent_version
    test_execution.simulator_agent = simulator_agent
    test_execution.scenario_ids = [str(scenario.id)]
    test_execution.save(
        update_fields=[
            "agent_definition",
            "agent_version",
            "simulator_agent",
            "scenario_ids",
        ]
    )

    response = auth_client.post(
        f"/simulate/test-executions/{test_execution.id}/chat/call-executions/batch/",
        {},
        format="json",
    )

    assert response.status_code == 200
    result = response.data["result"]
    assert len(result["call_execution_ids"]) == 1
    call_execution = CallExecution.objects.get(id=result["call_execution_ids"][0])
    assert call_execution.test_execution == test_execution
    assert call_execution.scenario == scenario
    assert call_execution.simulation_call_type == CallExecution.SimulationCallType.TEXT
    assert call_execution.call_metadata["call_channel"] == "chat"
    assert call_execution.call_metadata["call_direction"] == "inbound"


# ============================================================================
# Tests for initiate_chat
# ============================================================================


@pytest.mark.unit
class TestInitiateChat:
    """Tests for the initiate_chat function."""

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_initiate_chat_success(
        self,
        mock_check_balance,
        mock_chat_service_manager,
        call_execution,
        organization,
        workspace,
    ):
        """Successfully initiate a chat session with all required setup."""
        # Mock balance check
        mock_check_balance.return_value = (True, 100.0, 10.0, None)

        # Mock ChatServiceManager responses
        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance
        mock_service_instance.provider.value = "langgraph"

        mock_service_instance.create_assistant.return_value = CreateAssistantResult(
            success=True,
            assistant_id="asst-test-123",
            provider_data={"type": "langgraph"},
        )

        mock_service_instance.create_session.return_value = CreateSessionResult(
            success=True,
            session_id="session-test-123",
            messages=[],
        )

        # Execute
        result = initiate_chat(call_execution, organization, workspace)

        # Assert
        assert result is not None
        assert len(result) == 1
        # Simulator (AI customer) always speaks as ChatRole.USER
        assert result[0].role == ChatRole.USER
        assert result[0].content == "Hi!"

        # Verify call_execution was updated
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.assistant_id == "asst-test-123"
        assert call_execution.call_metadata["chat_session_id"] == "session-test-123"
        assert (
            call_execution.call_metadata["simulation_assistant_id"] == "asst-test-123"
        )

        # Verify assistant was created
        mock_service_instance.create_assistant.assert_called_once()

        # Verify chat session was created
        mock_service_instance.create_session.assert_called_once()

        # Verify chat message was stored
        # Note: initiate_chat stores initial message as USER role (simulator/customer)
        assert ChatMessageModel.objects.filter(
            call_execution=call_execution,
            role=ChatMessageModel.RoleChoices.USER,
        ).exists()

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_initiate_chat_insufficient_balance(
        self,
        mock_check_balance,
        mock_chat_service_manager,
        call_execution,
        organization,
        workspace,
    ):
        """Chat initiation should fail gracefully when balance is insufficient."""
        # Mock insufficient balance
        mock_check_balance.return_value = (
            False,
            5.0,
            10.0,
            "Insufficient balance: current=5.0, required=10.0",
        )

        # Execute and expect exception
        with pytest.raises(Exception) as exc_info:
            initiate_chat(call_execution, organization, workspace)

        assert "Insufficient balance" in str(exc_info.value)

        # Verify call_execution was marked as failed
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert "Insufficient balance" in call_execution.ended_reason

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_initiate_chat_insufficient_balance_under_a_claim(
        self,
        mock_check_balance,
        mock_chat_service_manager,
        call_execution,
        organization,
        workspace,
    ):
        """Under a start claim, the failure write after the balance FAILED is
        fenced on that FAILED only: it lands on this initiate's own FAILED
        instead of losing the claim to it."""
        from simulate.services import chat_sim as chat_sim_service

        balance_error = "Insufficient balance: current=5.0, required=10.0"
        mock_check_balance.return_value = (False, 5.0, 10.0, balance_error)
        # The claim as the initiate view writes it: a start, the status as read.
        claimed_at = timezone.now()
        CallExecution.objects.filter(id=call_execution.id).update(started_at=claimed_at)
        call_execution.started_at = claimed_at

        with patch(
            "simulate.services.chat_sim._write_call_fields",
            wraps=chat_sim_service._write_call_fields,
        ) as write:
            # Not ChatStartClaimLost: the failure write still matches the row.
            with pytest.raises(ValueError, match="Error initiating chat"):
                initiate_chat(
                    call_execution, organization, workspace, claimed_at=claimed_at
                )

        # The balance write is fenced on the claimed status; the failure write
        # after it only on this initiate's own FAILED, so it can move nothing
        # else (a PENDING or ONGOING row no longer matches).
        [balance_write, failure_write] = write.call_args_list
        assert balance_write.args[1] == {
            "started_at": claimed_at,
            "status__in": [
                CallExecution.CallStatus.PENDING,
                CallExecution.CallStatus.ONGOING,
            ],
            "completed_at": None,
        }
        assert failure_write.args[1] == {
            "started_at": claimed_at,
            "status__in": [CallExecution.CallStatus.FAILED],
            "completed_at": None,
        }
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.ended_reason == (
            f"Insufficient balance for call {call_execution.id}: {balance_error}"
        )
        assert call_execution.ended_at is not None
        assert call_execution.started_at == claimed_at
        mock_chat_service_manager.assert_not_called()

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_initiate_chat_with_custom_initial_message(
        self,
        mock_check_balance,
        mock_chat_service_manager,
        call_execution,
        organization,
        workspace,
    ):
        """Chat should use custom initial message from call_metadata."""
        # Setup
        custom_message = "Welcome to our support chat! How can I help you today?"
        call_execution.call_metadata["initial_message"] = custom_message
        call_execution.save()

        mock_check_balance.return_value = (True, 100.0, 10.0, None)

        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance
        mock_service_instance.provider.value = "langgraph"

        mock_service_instance.create_assistant.return_value = CreateAssistantResult(
            success=True,
            assistant_id="asst-123",
        )
        mock_service_instance.create_session.return_value = CreateSessionResult(
            success=True,
            session_id="session-123",
            messages=[],
        )

        # Execute
        result = initiate_chat(call_execution, organization, workspace)

        # Assert
        assert result[0].content == custom_message

        # Verify chat session was created with custom initial message
        create_session_call = mock_service_instance.create_session.call_args
        assert create_session_call.kwargs["initial_message"].content == custom_message

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_initiate_chat_updates_test_execution_status(
        self,
        mock_check_balance,
        mock_chat_service_manager,
        call_execution,
        organization,
        workspace,
    ):
        """Test execution should transition from PENDING to RUNNING on first chat."""
        # Setup
        mock_check_balance.return_value = (True, 100.0, 10.0, None)

        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance
        mock_service_instance.provider.value = "langgraph"

        mock_service_instance.create_assistant.return_value = CreateAssistantResult(
            success=True,
            assistant_id="asst-123",
        )
        mock_service_instance.create_session.return_value = CreateSessionResult(
            success=True,
            session_id="session-123",
            messages=[],
        )

        # Verify initial state
        assert (
            call_execution.test_execution.status
            == TestExecution.ExecutionStatus.PENDING
        )

        # Execute
        initiate_chat(call_execution, organization, workspace)

        # Assert
        call_execution.test_execution.refresh_from_db()
        assert (
            call_execution.test_execution.status
            == TestExecution.ExecutionStatus.RUNNING
        )

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_initiate_chat_service_failure(
        self,
        mock_check_balance,
        mock_chat_service_manager,
        call_execution,
        organization,
        workspace,
    ):
        """Chat initiation should handle service failures gracefully."""
        # Setup
        mock_check_balance.return_value = (True, 100.0, 10.0, None)

        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance
        mock_service_instance.provider.value = "langgraph"

        mock_service_instance.create_assistant.return_value = CreateAssistantResult(
            success=False,
            error="Service unavailable",
        )

        # Execute and expect exception
        with pytest.raises(Exception) as exc_info:
            initiate_chat(call_execution, organization, workspace)

        assert "Error initiating chat" in str(exc_info.value)


# ============================================================================
# Tests for TestExecutor._check_call_balance
# ============================================================================


@pytest.mark.unit
class TestCheckCallBalance:
    """Regression tests for the postpaid metering gate used by chat sims."""

    @patch("simulate.services.test_executor.check_usage")
    def test_paid_plan_is_allowed(self, mock_check_usage, organization):
        """Regression for TH-4313: paid plans (e.g. PAYG+Scale) must not be
        blocked by the legacy wallet_balance gate. ``check_usage`` returns
        ``allowed=True`` for paid plans, which must propagate as a pass."""
        from simulate.pydantic_schemas.chat import SimulationCallType
        from simulate.services.test_executor import TestExecutor

        try:
            from ee.usage.schemas.events import CheckResult
        except ImportError:
            from types import SimpleNamespace

            def CheckResult(**kwargs):
                return SimpleNamespace(**kwargs)

        mock_check_usage.return_value = CheckResult(allowed=True)

        executor = TestExecutor()
        allowed, balance, cost, err = executor._check_call_balance(
            organization, call_type=SimulationCallType.TEXT
        )

        assert allowed is True
        assert balance == 0
        assert cost == 0
        assert err is None
        mock_check_usage.assert_called_once_with(str(organization.id), "text_call")

    @patch("simulate.services.test_executor.check_usage")
    def test_free_tier_limit_blocks(self, mock_check_usage, organization):
        """Free-tier caps enforced: disallowed result propagates the reason."""
        from simulate.pydantic_schemas.chat import SimulationCallType
        from simulate.services.test_executor import TestExecutor

        try:
            from ee.usage.schemas.events import CheckResult
        except ImportError:
            from types import SimpleNamespace

            def CheckResult(**kwargs):
                return SimpleNamespace(**kwargs)

        mock_check_usage.return_value = CheckResult(
            allowed=False,
            reason="Free tier text tokens limit reached",
            error_code="FREE_TIER_LIMIT",
        )

        executor = TestExecutor()
        allowed, _, _, err = executor._check_call_balance(
            organization, call_type=SimulationCallType.TEXT
        )

        assert allowed is False
        assert err == "Free tier text tokens limit reached"

    @patch("simulate.services.test_executor.check_usage")
    def test_redis_failure_fails_closed(self, mock_check_usage, organization):
        """If Redis is unavailable, ``check_usage`` raises. The method must
        fail closed (``allowed=False``) rather than silently allowing calls."""
        from simulate.pydantic_schemas.chat import SimulationCallType
        from simulate.services.test_executor import TestExecutor

        mock_check_usage.side_effect = RuntimeError("Redis unreachable")

        executor = TestExecutor()
        allowed, _, _, err = executor._check_call_balance(
            organization, call_type=SimulationCallType.TEXT
        )

        assert allowed is False
        assert err == "Error checking balance."
        assert "Redis unreachable" not in err


# ============================================================================
# Tests for send_message_to_chat
# ============================================================================


@pytest.mark.unit
class TestSendMessageToChat:
    """Tests for the send_message_to_chat function."""

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.tasks.chat_sim.store_chat_messages.apply_async")
    def test_send_message_success(
        self,
        mock_store_task,
        mock_chat_service_manager,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Successfully send a message and receive response."""
        # Setup
        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance

        input_messages = [ChatMessage(role=ChatRole.USER, content="Hello")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Hi there!")]

        mock_service_instance.get_session.return_value = GetSessionResult(
            success=True,
            session_id="test-session-123",
            name="Test Session",
            status="active",
            assistant_id="asst-123",
            messages=[],
        )

        mock_service_instance.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=input_messages,
            output_messages=output_messages,
            message_id="msg-123",
            has_chat_ended=False,
        )

        # Execute
        result = send_message_to_chat(
            ongoing_call_execution,
            organization,
            workspace,
            input_messages,
        )

        # Assert
        assert result is not None
        assert result["input_message"] == input_messages
        assert result["output_message"] == output_messages
        assert result["chat_ended"] is False

        # Verify task was triggered
        mock_store_task.assert_called_once()

        # Verify call execution status unchanged (chat not ended)
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ONGOING

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.tasks.chat_sim.store_chat_messages.apply_async")
    def test_send_message_chat_ends(
        self,
        mock_store_task,
        mock_chat_service_manager,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Call execution should be marked as analyzing when chat ends (metrics/evals still pending)."""
        # Setup
        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance

        input_messages = [ChatMessage(role=ChatRole.USER, content="Goodbye")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Take care!")]

        mock_service_instance.get_session.return_value = GetSessionResult(
            success=True,
            session_id="test-session-123",
            name="Test Session",
            status="active",
            assistant_id="asst-123",
            messages=[],
        )

        mock_service_instance.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=input_messages,
            output_messages=output_messages,
            message_id="msg-123",
            has_chat_ended=True,  # Chat ended
        )

        # Execute
        result = send_message_to_chat(
            ongoing_call_execution,
            organization,
            workspace,
            input_messages,
        )

        # Assert
        assert result["chat_ended"] is True

        # Verify call execution marked as analyzing (not completed yet - metrics/evals still pending)
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ANALYZING
        assert ongoing_call_execution.completed_at is not None

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch(
        "simulate.tasks.chat_sim.store_chat_messages.apply_async",
        side_effect=TimeoutError("temporal dispatch timed out"),
    )
    def test_send_message_store_dispatch_failure_falls_back_sync(
        self,
        mock_store_task,
        mock_chat_service_manager,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Chat response should survive async store dispatch failure."""
        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance

        input_messages = [ChatMessage(role=ChatRole.USER, content="Goodbye")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Take care!")]

        mock_service_instance.get_session.return_value = GetSessionResult(
            success=True,
            session_id="test-session-123",
            name="Test Session",
            status="active",
            assistant_id="asst-123",
            messages=[],
        )
        mock_service_instance.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=input_messages,
            output_messages=output_messages,
            message_id="msg-123",
            has_chat_ended=False,
        )

        result = send_message_to_chat(
            ongoing_call_execution,
            organization,
            workspace,
            input_messages,
        )

        assert result["chat_ended"] is False
        mock_store_task.assert_called_once()
        assert (
            ChatMessageModel.objects.filter(
                call_execution=ongoing_call_execution
            ).count()
            == 2
        )

        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ONGOING
        assert ongoing_call_execution.completed_at is None

    @patch("simulate.services.chat_sim.ChatServiceManager")
    def test_send_message_to_non_ongoing_call(
        self,
        mock_chat_service_manager,
        call_execution,
        organization,
        workspace,
    ):
        """Sending message to non-ongoing call should raise exception."""
        # Setup - call_execution is in PENDING status
        input_messages = [ChatMessage(role=ChatRole.USER, content="Hello")]

        # Execute and expect exception
        with pytest.raises(Exception) as exc_info:
            send_message_to_chat(
                call_execution,
                organization,
                workspace,
                input_messages,
            )

        assert "Call execution is not ongoing" in str(exc_info.value)

    @patch("simulate.services.chat_sim.ChatServiceManager")
    def test_send_message_without_session_id(
        self,
        mock_chat_service_manager,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Should raise exception when chat session ID is missing."""
        # Setup - remove session ID
        ongoing_call_execution.call_metadata = {}
        ongoing_call_execution.save()

        input_messages = [ChatMessage(role=ChatRole.USER, content="Hello")]

        # Execute and expect exception
        with pytest.raises(Exception) as exc_info:
            send_message_to_chat(
                ongoing_call_execution,
                organization,
                workspace,
                input_messages,
            )

        assert "Chat session ID not found" in str(exc_info.value)

    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.tasks.chat_sim.store_chat_messages.apply_async")
    def test_send_message_with_metrics(
        self,
        mock_store_task,
        mock_chat_service_manager,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Metrics should be passed to store_chat_messages task."""
        # Setup
        mock_service_instance = MagicMock()
        mock_chat_service_manager.return_value = mock_service_instance

        input_messages = [ChatMessage(role=ChatRole.USER, content="Hello")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Hi!")]

        mock_service_instance.get_session.return_value = GetSessionResult(
            success=True,
            session_id="test-session-123",
            name="Test",
            status="active",
            assistant_id="asst-123",
            messages=[],
        )

        mock_service_instance.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=input_messages,
            output_messages=output_messages,
            message_id="msg-123",
            has_chat_ended=False,
        )

        metrics = {"latency": 250, "tokens": 15}

        # Execute
        send_message_to_chat(
            ongoing_call_execution,
            organization,
            workspace,
            input_messages,
            metrics=metrics,
        )

        # Assert - verify metrics passed to task
        mock_store_task.assert_called_once()
        call_args = mock_store_task.call_args
        assert call_args.kwargs["args"][-1] == metrics


# ============================================================================
# Tests for store_chat_messages
# ============================================================================


@pytest.mark.integration
class TestStoreChatMessages:
    """Tests for the store_chat_messages function."""

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    def test_store_messages_success(
        self,
        mock_eval_task,
        mock_close_connections,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Successfully store chat messages to database."""
        # Setup
        input_messages = [ChatMessage(role=ChatRole.USER, content="Test message")]
        output_messages = [
            ChatMessage(role=ChatRole.ASSISTANT, content="Response message")
        ]

        # Execute
        result = store_chat_messages(
            call_execution_id=str(ongoing_call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=False,
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
        )

        # Assert
        assert result is True

        # Verify messages were stored
        # Note: store_chat_messages swaps roles - input (USER) becomes ASSISTANT, output (ASSISTANT) becomes USER
        stored_messages = ChatMessageModel.objects.filter(
            call_execution=ongoing_call_execution
        )
        assert stored_messages.count() == 2  # Input + output

        # Input messages (USER on wire = agent-under-test) are stored as ASSISTANT
        assistant_message = stored_messages.filter(
            role=ChatMessageModel.RoleChoices.ASSISTANT
        ).first()
        assert assistant_message is not None
        assert assistant_message.messages == ["Test message"]

        # Output messages (ASSISTANT on wire = simulator) are stored as USER
        user_message = stored_messages.filter(
            role=ChatMessageModel.RoleChoices.USER
        ).first()
        assert user_message is not None
        assert user_message.messages == ["Response message"]

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    @patch("simulate.tasks.chat_sim._aggregate_chat_metrics")
    def test_store_messages_triggers_eval_on_chat_end(
        self,
        mock_aggregate,
        mock_eval_task,
        mock_monitor_task,
        mock_close_connections,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Evaluations should be triggered when chat ends."""
        # Setup
        input_messages = [ChatMessage(role=ChatRole.USER, content="Goodbye")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")]

        # Execute
        store_chat_messages(
            call_execution_id=str(ongoing_call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=True,  # Chat ended
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
        )

        # Assert
        mock_aggregate.assert_called_once_with(ongoing_call_execution)
        mock_eval_task.assert_called_once()
        mock_monitor_task.assert_called_once()

        # Verify eval_started flag was set
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.call_metadata.get("eval_started") is True

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch(
        "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async",
        side_effect=TimeoutError("monitor dispatch timed out"),
    )
    @patch(
        "simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async",
        side_effect=TimeoutError("eval dispatch timed out"),
    )
    @patch("simulate.tasks.chat_sim._aggregate_chat_metrics")
    @patch("simulate.services.test_executor.TestExecutor._deduct_call_cost")
    def test_store_messages_completes_call_when_terminal_dispatch_fails(
        self,
        mock_deduct_cost,
        mock_aggregate,
        mock_eval_task,
        mock_monitor_task,
        mock_close_connections,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Terminal chat persistence should not fail on downstream dispatch timeouts."""
        input_messages = [ChatMessage(role=ChatRole.USER, content="Goodbye")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")]

        result = store_chat_messages(
            call_execution_id=str(ongoing_call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=True,
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
        )

        assert result is True
        mock_aggregate.assert_called_once()
        mock_deduct_cost.assert_called_once()
        mock_eval_task.assert_called_once()
        mock_monitor_task.assert_called_once()
        assert (
            ChatMessageModel.objects.filter(
                call_execution=ongoing_call_execution
            ).count()
            == 2
        )

        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.COMPLETED
        assert ongoing_call_execution.call_metadata.get("eval_started") is False
        assert (
            ongoing_call_execution.call_metadata.get("eval_dispatch_failed")
            == "eval dispatch timed out"
        )

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    def test_store_messages_with_metrics(
        self,
        mock_eval_task,
        mock_close_connections,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Metrics should be stored with messages."""
        # Setup
        input_messages = [ChatMessage(role=ChatRole.USER, content="Hello")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Hi!")]
        metrics = {"latency": 250, "tokens": 20}

        # Execute
        store_chat_messages(
            call_execution_id=str(ongoing_call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=False,
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
            metrics=metrics,
        )

        # Assert
        assistant_message = ChatMessageModel.objects.filter(
            call_execution=ongoing_call_execution,
            role=ChatMessageModel.RoleChoices.ASSISTANT,
        ).first()

        assert assistant_message is not None
        assert assistant_message.latency_ms == 250

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    def test_store_messages_handles_dict_input(
        self,
        mock_eval_task,
        mock_close_connections,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Function should handle dict input (from Temporal serialization)."""
        # Setup - messages as dicts (simulating Temporal serialization)
        input_messages = [{"role": "user", "content": "Test"}]
        output_messages = [{"role": "assistant", "content": "Response"}]

        # Execute
        result = store_chat_messages(
            call_execution_id=str(ongoing_call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=False,
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
        )

        # Assert
        assert result is True

        # Verify messages were stored correctly
        stored_messages = ChatMessageModel.objects.filter(
            call_execution=ongoing_call_execution
        )
        assert stored_messages.count() == 2

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    def test_store_messages_handles_invalid_call_execution(
        self,
        mock_close_connections,
        organization,
        workspace,
    ):
        """Function should return None on invalid call execution ID."""
        # Setup
        invalid_id = str(uuid.uuid4())
        input_messages = [ChatMessage(role=ChatRole.USER, content="Test")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Response")]

        # Execute
        result = store_chat_messages(
            call_execution_id=invalid_id,
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=False,
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
        )

        # Assert
        assert result is None


# ============================================================================
# Tests for monitor_test_execution_for_chat
# ============================================================================


@pytest.mark.integration
class TestMonitorTestExecutionForChat:
    """Tests for the monitor_test_execution_for_chat function."""

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.eval_summary_tasks.run_eval_summary_task.apply_async")
    def test_monitor_marks_completed_when_no_calls(
        self,
        mock_eval_summary,
        mock_close_connections,
        test_execution,
    ):
        """Test execution should be marked completed when no call executions
        exist; its summary is marked not current and no summary is queued."""
        # A run this old gets no more chats
        TestExecution.objects.filter(id=test_execution.id).update(
            created_at=timezone.now() - EMPTY_CHAT_RUN_GRACE - timedelta(minutes=1)
        )

        # Execute
        monitor_test_execution_for_chat(str(test_execution.id))

        # Assert
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert (
            test_execution.eval_explanation_summary_status
            == EvalExplanationSummaryStatus.PENDING
        )
        mock_eval_summary.assert_not_called()

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.eval_summary_tasks.run_eval_summary_task.apply_async")
    def test_monitor_marks_completed_when_all_calls_completed(
        self,
        mock_eval_summary,
        mock_close_connections,
        test_execution,
        scenario,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        """Test execution marked completed when all calls are completed."""
        # Setup - create completed call executions
        for i in range(3):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+123456789{i}",
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                call_metadata={"eval_started": True, "eval_completed": True},
            )

        # Execute: the settle completes the run; no summary is queued, even
        # after the commit.
        with django_capture_on_commit_callbacks(execute=True):
            monitor_test_execution_for_chat(str(test_execution.id))

        # Assert
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        mock_eval_summary.assert_not_called()

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    def test_monitor_marks_evaluating_when_evals_running(
        self,
        mock_close_connections,
        test_execution,
        scenario,
        organization,
        workspace,
    ):
        """Test execution marked EVALUATING when evaluations have started."""
        # Setup - create call with eval started but not completed
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"eval_started": True, "eval_completed": False},
        )

        # Execute
        monitor_test_execution_for_chat(str(test_execution.id))

        # Assert - get fresh object from DB
        test_execution = TestExecution.objects.get(id=test_execution.id)
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    def test_monitor_waits_when_calls_still_running(
        self,
        mock_close_connections,
        test_execution,
        scenario,
        organization,
        workspace,
    ):
        """Test execution status unchanged when calls still running (not yet completed)."""
        # Setup - create call still in progress
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.ONGOING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        # Execute
        monitor_test_execution_for_chat(str(test_execution.id))

        # Assert - status stays unchanged (PENDING) since no calls have completed yet.
        # EVALUATING should only be set when completed calls have evals in progress.
        test_execution = TestExecution.objects.get(id=test_execution.id)
        assert test_execution.status == TestExecution.ExecutionStatus.PENDING

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    def test_monitor_stays_running_while_a_call_still_runs(
        self,
        mock_close_connections,
        test_execution,
        scenario,
        organization,
        workspace,
    ):
        """EVALUATING must not fire while any call is still running, even if a
        completed call already has evals in progress (matches the native rollup:
        all calls must leave the voice leg first)."""
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.save(update_fields=["status"])

        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"eval_started": True, "eval_completed": False},
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567891",
            status=CallExecution.CallStatus.ONGOING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        monitor_test_execution_for_chat(str(test_execution.id))

        test_execution = TestExecution.objects.get(id=test_execution.id)
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    def test_monitor_handles_mixed_call_statuses(
        self,
        mock_close_connections,
        test_execution,
        scenario,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        """Monitor handles mix of completed, failed, and cancelled calls."""
        # Setup - create calls with different statuses
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567891",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"eval_started": True, "eval_completed": True},
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567892",
            status=CallExecution.CallStatus.FAILED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        # Execute: the settle completes the run; no summary is queued, even
        # after the commit.
        with (
            patch(
                "simulate.tasks.eval_summary_tasks.run_eval_summary_task.apply_async"
            ) as mock_eval,
            django_capture_on_commit_callbacks(execute=True),
        ):
            monitor_test_execution_for_chat(str(test_execution.id))

        # Assert - should be marked completed
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        mock_eval.assert_not_called()

    @pytest.mark.django_db
    def test_monitor_handles_invalid_test_execution_id(self):
        """Monitor should handle invalid test execution ID gracefully."""
        # Setup
        invalid_id = str(uuid.uuid4())

        # Execute - should not raise exception
        result = monitor_test_execution_for_chat(invalid_id)

        # Assert
        assert result is None


# ============================================================================
# Tests for monitor_chat_test_executions
# ============================================================================


@pytest.mark.integration
class TestMonitorChatTestExecutions:
    """Tests for the monitor_chat_test_executions batch monitoring function."""

    @pytest.fixture(autouse=True)
    def fresh_cursor(self):
        """The rotation cursor lives in the cache, which outlives each test's
        database rollback: every test starts from the oldest open run."""
        cache.clear()
        yield
        cache.clear()

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_processes_active_test_executions(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
    ):
        """Should process active test executions in batches."""
        # Setup - create multiple active test executions
        test_executions = []
        for _ in range(5):
            te = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                agent_definition=agent_definition,
                picked_up_by_executor=False,
            )
            test_executions.append(te)

        # Execute
        monitor_chat_test_executions()

        # Assert - all 5 should be processed (batch size is 10)
        assert mock_monitor_task.call_count == 5

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_respects_batch_size(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
    ):
        """Should process only batch size (10) test executions at a time."""
        # Setup - create more than batch size
        for _ in range(15):
            TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                agent_definition=agent_definition,
                picked_up_by_executor=False,
            )

        # Execute
        monitor_chat_test_executions()

        # Assert - should process only 10 (batch size)
        assert mock_monitor_task.call_count == 10

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_filters_by_agent_type_text(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        run_test,
    ):
        """Should only process TEXT agent type test executions."""
        # Setup - create TEXT agent test execution
        text_agent = AgentDefinition.objects.create(
            agent_name="Text Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Test text agent",
            organization=organization,
            workspace=workspace,
        )
        text_test_exec = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            agent_definition=text_agent,
            picked_up_by_executor=False,
        )

        # Create VOICE agent test execution (should be ignored)
        voice_agent = AgentDefinition.objects.create(
            agent_name="Voice Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            description="Test voice agent",
            organization=organization,
            workspace=workspace,
        )
        TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            agent_definition=voice_agent,
            picked_up_by_executor=False,
        )

        # Execute
        monitor_chat_test_executions()

        # Assert - only TEXT agent test execution should be processed
        assert mock_monitor_task.call_count == 1
        mock_monitor_task.assert_called_with(args=(str(text_test_exec.id),))

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_ignores_picked_up_executions(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
    ):
        """Should ignore test executions already picked up by executor."""
        # Setup - create test execution already picked up
        TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            agent_definition=agent_definition,
            picked_up_by_executor=True,  # Already picked up
        )

        # Execute
        monitor_chat_test_executions()

        # Assert - should not process any
        mock_monitor_task.assert_not_called()

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_processes_multiple_statuses(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
    ):
        """Should process PENDING, RUNNING, and EVALUATING statuses."""
        # Setup - create test executions with different active statuses
        statuses = [
            TestExecution.ExecutionStatus.PENDING,
            TestExecution.ExecutionStatus.RUNNING,
            TestExecution.ExecutionStatus.EVALUATING,
        ]

        for status in statuses:
            TestExecution.objects.create(
                run_test=run_test,
                status=status,
                agent_definition=agent_definition,
                picked_up_by_executor=False,
            )

        # Execute
        monitor_chat_test_executions()

        # Assert - all 3 should be processed
        assert mock_monitor_task.call_count == 3

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.notify_simulation_update")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_settles_a_newer_run_behind_more_than_a_batch_of_stuck_runs(
        self,
        mock_monitor_task,
        mock_notify,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
        scenario,
    ):
        """Older runs that never close must not keep a newer run from being
        monitored: a newer run whose calls are all terminal is rolled up."""
        oldest = timezone.now() - timedelta(hours=2)
        stuck_runs = []
        # One more stuck run than the monitor dispatches per tick.
        for minute in range(11):
            stuck = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.RUNNING,
                agent_definition=agent_definition,
                picked_up_by_executor=False,
            )
            TestExecution.objects.filter(id=stuck.id).update(
                created_at=oldest + timedelta(minutes=minute)
            )
            CallExecution.objects.create(
                test_execution=stuck,
                scenario=scenario,
                phone_number="+1234567890",
                status=CallExecution.CallStatus.ONGOING,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
            )
            stuck_runs.append(stuck)
        newer = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            agent_definition=agent_definition,
            picked_up_by_executor=False,
        )
        CallExecution.objects.create(
            test_execution=newer,
            scenario=scenario,
            phone_number="+1234567891",
            status=CallExecution.CallStatus.FAILED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        def run_inline(args=None, **_options):
            monitor_test_execution_for_chat._original_func(*args)

        mock_monitor_task.side_effect = run_inline

        # Two schedule ticks.
        monitor_chat_test_executions()
        monitor_chat_test_executions()

        dispatched = [c.kwargs["args"][0] for c in mock_monitor_task.call_args_list]
        assert str(newer.id) in dispatched
        newer.refresh_from_db()
        assert newer.status == TestExecution.ExecutionStatus.FAILED
        for stuck in stuck_runs:
            stuck.refresh_from_db()
            assert stuck.status == TestExecution.ExecutionStatus.RUNNING

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_rotates_through_every_open_run_in_bounded_batches(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
    ):
        """Each tick dispatches at most one batch, and consecutive ticks cover
        every open run before any run is dispatched again."""
        open_runs = [
            TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                agent_definition=agent_definition,
                picked_up_by_executor=False,
            )
            for _ in range(25)
        ]

        seen = set()
        for _ in range(3):
            mock_monitor_task.reset_mock()
            monitor_chat_test_executions()
            assert mock_monitor_task.call_count <= 10
            seen.update(c.kwargs["args"][0] for c in mock_monitor_task.call_args_list)

        assert seen == {str(run.id) for run in open_runs}

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_revisits_older_runs_while_new_runs_keep_arriving(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
    ):
        """A full batch of new open runs every tick must not keep the rotation
        away from older open runs: each older run is checked again."""
        base = timezone.now() - timedelta(hours=2)

        def open_run(created_at):
            run = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.RUNNING,
                agent_definition=agent_definition,
                picked_up_by_executor=False,
            )
            TestExecution.objects.filter(id=run.id).update(created_at=created_at)
            return run

        older_runs = [open_run(base + timedelta(minutes=i)) for i in range(15)]

        dispatch_counts = {}
        for tick in range(5):
            # A full batch of new open runs arrives before every tick.
            for i in range(10):
                open_run(base + timedelta(hours=1, minutes=tick, seconds=i))
            mock_monitor_task.reset_mock()
            monitor_chat_test_executions()
            assert mock_monitor_task.call_count == 10
            for c in mock_monitor_task.call_args_list:
                run_id = c.kwargs["args"][0]
                dispatch_counts[run_id] = dispatch_counts.get(run_id, 0) + 1

        for run in older_runs:
            assert dispatch_counts.get(str(run.id), 0) >= 2

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    def test_monitor_still_dispatches_when_the_cache_is_down(
        self,
        mock_monitor_task,
        mock_close_connections,
        organization,
        workspace,
        agent_definition,
        run_test,
    ):
        """An unreachable cache falls back to the oldest runs instead of
        skipping the tick."""
        for _ in range(3):
            TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                agent_definition=agent_definition,
                picked_up_by_executor=False,
            )
        down = MagicMock()
        down.get.side_effect = ConnectionError("cache unreachable")
        down.set.side_effect = ConnectionError("cache unreachable")

        with patch("simulate.tasks.chat_sim.cache", down):
            monitor_chat_test_executions()

        assert mock_monitor_task.call_count == 3


# ============================================================================
# Tests for monitor_chat_timeout_call_executions
# ============================================================================


def _backdate(call, *, created_minutes, started_minutes=None):
    """Age a call as if it was created (and last saved) that long ago."""
    now = timezone.now()
    fields = {
        "created_at": now - timedelta(minutes=created_minutes),
        "updated_at": now - timedelta(minutes=created_minutes),
    }
    if started_minutes is not None:
        fields["started_at"] = now - timedelta(minutes=started_minutes)
    CallExecution.objects.filter(id=call.id).update(**fields)


def _hosted_run(run_test, agent_definition):
    """A run the hosted runner drives: it has a hosted harness job."""
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        agent_definition=agent_definition,
    )
    _hosted_job(run_test, execution)
    return execution


def _hosted_job(run_test, execution):
    """A hosted harness job of the run, on that execution (or none)."""
    return HostedHarnessJob.no_workspace_objects.create(
        organization=run_test.organization,
        workspace=run_test.workspace,
        run_test=run_test,
        test_execution=execution,
        name="hosted-run",
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"source": {"kind": "github"}, "metadata": {}},
    )


def _text_call(execution, scenario, status, **fields):
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=status,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata=fields.pop("call_metadata", {}),
        **fields,
    )


def _stranded_retry_claim(execution, scenario, *, created_minutes, started_minutes):
    """A failed start whose retry claim was left PENDING (its initiate died
    before its release): it keeps the failure's reason and end time."""
    call = _text_call(
        execution,
        scenario,
        CallExecution.CallStatus.PENDING,
        ended_reason="provider down",
        ended_at=timezone.now() - timedelta(minutes=started_minutes + 1),
    )
    _backdate(call, created_minutes=created_minutes, started_minutes=started_minutes)
    call.refresh_from_db()
    return call


@pytest.mark.integration
@patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
class TestMonitorChatTimeoutCallExecutions:
    """The 30-minute chat timeout times only native chats that started, from
    their last activity, and rolls up the run of every chat it fails."""

    def test_started_chat_idle_for_31_minutes_is_failed_with_a_reason(
        self, mock_monitor, ongoing_call_execution, test_execution
    ):
        _backdate(ongoing_call_execution, created_minutes=31, started_minutes=31)

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.ended_reason
        assert call.completed_at is not None
        mock_monitor.assert_called_once_with(args=(str(test_execution.id),))

    def test_timeout_is_measured_from_started_at_not_created_at(
        self, mock_monitor, ongoing_call_execution
    ):
        # Only the start is old: the row itself was written just now.
        CallExecution.objects.filter(id=ongoing_call_execution.id).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.ended_reason

    def test_chat_created_long_ago_but_started_recently_keeps_running(
        self, mock_monitor, ongoing_call_execution
    ):
        _backdate(ongoing_call_execution, created_minutes=31, started_minutes=5)

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.status == CallExecution.CallStatus.ONGOING
        assert call.ended_reason is None
        mock_monitor.assert_not_called()

    def test_chat_with_a_recent_message_keeps_running(
        self, mock_monitor, ongoing_call_execution, organization, workspace
    ):
        _backdate(ongoing_call_execution, created_minutes=40, started_minutes=40)
        ChatMessageModel.objects.create(
            call_execution=ongoing_call_execution,
            role=ChatRole.USER,
            messages=["Still here"],
            content=[{"role": "user", "content": "Still here"}],
            session_id="test-session-123",
            organization=organization,
            workspace=workspace,
        )

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.status == CallExecution.CallStatus.ONGOING
        mock_monitor.assert_not_called()

    def test_pending_native_chat_is_not_timed_out_before_it_starts(
        self, mock_monitor, call_execution
    ):
        _backdate(call_execution, created_minutes=31)

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=call_execution.id)
        assert call.status == CallExecution.CallStatus.PENDING
        assert call.completed_at is None

    def test_externally_driven_chats_are_left_alone(
        self, mock_monitor, test_execution, run_test, scenario, agent_definition
    ):
        # An ALK call flipped ONGOING by its start ping has no started_at.
        alk_call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.ONGOING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"call_channel": "chat", "external_runner": "alk"},
        )
        _backdate(alk_call, created_minutes=40)
        # A call on a hosted run is that runner's to end, even with its
        # marker cleared by a rerun.
        hosted = _hosted_run(run_test, agent_definition)
        executor_call = CallExecution.objects.create(
            test_execution=hosted,
            scenario=scenario,
            status=CallExecution.CallStatus.ONGOING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )
        _backdate(executor_call, created_minutes=40, started_minutes=40)

        monitor_chat_timeout_call_executions._original_func()

        alk_call.refresh_from_db()
        executor_call.refresh_from_db()
        assert alk_call.status == CallExecution.CallStatus.ONGOING
        assert executor_call.status == CallExecution.CallStatus.ONGOING
        mock_monitor.assert_not_called()

    def test_queued_prompt_chat_stays_queued(
        self, mock_monitor, organization, workspace, scenario
    ):
        prompt_run = RunTest.objects.create(
            name="Prompt chat run",
            organization=organization,
            workspace=workspace,
            source_type=RunTest.SourceTypes.PROMPT,
        )
        execution = TestExecution.objects.create(
            run_test=prompt_run,
            status=TestExecution.ExecutionStatus.RUNNING,
            total_scenarios=1,
            total_calls=1,
        )
        queued = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.REGISTERED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"source_type": "prompt"},
        )
        _backdate(queued, created_minutes=31)

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=queued.id)
        assert call.status == CallExecution.CallStatus.REGISTERED
        assert call.completed_at is None
        mock_monitor.assert_not_called()

    @patch("simulate.tasks.chat_sim.run_single_prompt_chat.apply_async")
    def test_prompt_chat_claimed_after_a_long_queue_is_timed_from_its_claim(
        self, mock_run_chat, mock_monitor, organization, workspace, scenario
    ):
        prompt_run = RunTest.objects.create(
            name="Prompt chat run",
            organization=organization,
            workspace=workspace,
            source_type=RunTest.SourceTypes.PROMPT,
        )
        execution = TestExecution.objects.create(
            run_test=prompt_run,
            status=TestExecution.ExecutionStatus.RUNNING,
            total_scenarios=1,
            total_calls=1,
        )
        queued = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.REGISTERED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"source_type": "prompt"},
        )
        _backdate(queued, created_minutes=31)

        # Claimed now; its worker has not stamped started_at yet.
        assert process_prompt_based_chat_simulations._original_func() == 1
        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=queued.id)
        assert call.status == CallExecution.CallStatus.ONGOING
        assert call.started_at is None
        mock_monitor.assert_not_called()

    @patch("simulate.tasks.chat_sim.notify_simulation_update")
    def test_run_of_a_timed_out_chat_is_rolled_up_when_dispatch_fails(
        self, mock_notify, mock_monitor, ongoing_call_execution, test_execution
    ):
        mock_monitor.side_effect = RuntimeError("broker down")
        _backdate(ongoing_call_execution, created_minutes=31, started_minutes=31)

        monitor_chat_timeout_call_executions._original_func()

        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.FAILED

    def test_claimed_chat_whose_worker_never_started_is_timed_from_its_claim(
        self, mock_monitor, ongoing_call_execution
    ):
        # Claimed 31 minutes ago, and its worker never stamped started_at.
        _backdate(ongoing_call_execution, created_minutes=31)

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.started_at is None
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.ended_reason

    def test_idle_native_chat_in_a_run_a_rerun_flagged_is_timed_out(
        self, mock_monitor, run_test, agent_definition, scenario
    ):
        # An eval-only rerun accepted mid-run flags the run until it ends.
        flagged = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            agent_definition=agent_definition,
            picked_up_by_executor=True,
        )
        chat = _text_call(flagged, scenario, CallExecution.CallStatus.ONGOING)
        _backdate(chat, created_minutes=40, started_minutes=40)

        monitor_chat_timeout_call_executions._original_func()

        chat.refresh_from_db()
        assert chat.status == CallExecution.CallStatus.FAILED
        mock_monitor.assert_called_once_with(args=(str(flagged.id),))

    def test_unstarted_rows_of_an_abandoned_sdk_batch_are_closed_and_rolled_up(
        self, mock_monitor, test_execution, scenario
    ):
        rows = [
            _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
            for _ in range(2)
        ]
        for row in rows:
            _backdate(row, created_minutes=121)

        monitor_chat_timeout_call_executions._original_func()

        for row in rows:
            row.refresh_from_db()
            assert row.status == CallExecution.CallStatus.FAILED
            assert row.completed_at is not None
            assert "never started" in row.ended_reason
        mock_monitor.assert_called_once_with(args=(str(test_execution.id),))

    def test_unstarted_rows_of_a_batch_still_in_progress_are_left_alone(
        self, mock_monitor, test_execution, scenario
    ):
        waiting = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(waiting, created_minutes=130)
        # The SDK started the batch's previous chat ten minutes ago.
        current = _text_call(test_execution, scenario, CallExecution.CallStatus.ONGOING)
        _backdate(current, created_minutes=130, started_minutes=10)

        monitor_chat_timeout_call_executions._original_func()

        waiting.refresh_from_db()
        current.refresh_from_db()
        assert waiting.status == CallExecution.CallStatus.PENDING
        assert current.status == CallExecution.CallStatus.ONGOING
        mock_monitor.assert_not_called()

    def test_a_recent_message_on_another_chat_keeps_the_batch_open(
        self, mock_monitor, test_execution, scenario, organization, workspace
    ):
        waiting = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(waiting, created_minutes=130)
        finished = _text_call(
            test_execution, scenario, CallExecution.CallStatus.COMPLETED
        )
        _backdate(finished, created_minutes=130, started_minutes=130)
        # The batch's previous chat was still talking a few minutes ago.
        message = ChatMessageModel.objects.create(
            call_execution=finished,
            role=ChatRole.USER,
            messages=["Thanks, that's all"],
            content=[{"role": "user", "content": "Thanks, that's all"}],
            session_id="test-session-123",
            organization=organization,
            workspace=workspace,
        )
        ChatMessageModel.objects.filter(id=message.id).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )

        monitor_chat_timeout_call_executions._original_func()

        waiting.refresh_from_db()
        assert waiting.status == CallExecution.CallStatus.PENDING
        mock_monitor.assert_not_called()

    def test_an_unstarted_row_left_with_a_stale_start_claim_is_closed(
        self, mock_monitor, test_execution, scenario
    ):
        # The SDK claimed the row to start it, then its process died.
        claimed = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(claimed, created_minutes=130, started_minutes=125)

        monitor_chat_timeout_call_executions._original_func()

        claimed.refresh_from_db()
        assert claimed.status == CallExecution.CallStatus.FAILED
        assert "never started" in claimed.ended_reason
        mock_monitor.assert_called_once_with(args=(str(test_execution.id),))

    def test_a_fresh_start_claim_keeps_the_batch_open(
        self, mock_monitor, test_execution, scenario
    ):
        claimed = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(claimed, created_minutes=130, started_minutes=5)
        waiting = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(waiting, created_minutes=130)

        monitor_chat_timeout_call_executions._original_func()

        claimed.refresh_from_db()
        waiting.refresh_from_db()
        assert claimed.status == CallExecution.CallStatus.PENDING
        assert waiting.status == CallExecution.CallStatus.PENDING
        mock_monitor.assert_not_called()

    def test_a_recent_rerun_reset_keeps_the_batch_open(
        self, mock_monitor, test_execution, scenario
    ):
        reset = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(reset, created_minutes=130)
        snapshot = CallExecutionSnapshot.objects.create(
            call_execution=reset,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        )

        monitor_chat_timeout_call_executions._original_func()

        reset.refresh_from_db()
        assert reset.status == CallExecution.CallStatus.PENDING
        mock_monitor.assert_not_called()

        # Once the reset itself is two hours old, the row is closed.
        CallExecutionSnapshot.objects.filter(id=snapshot.id).update(
            created_at=timezone.now() - timedelta(minutes=125)
        )
        monitor_chat_timeout_call_executions._original_func()

        reset.refresh_from_db()
        assert reset.status == CallExecution.CallStatus.FAILED
        mock_monitor.assert_called_once_with(args=(str(test_execution.id),))

    def test_a_run_whose_hosted_job_was_deleted_is_still_left_to_its_runner(
        self, mock_monitor, run_test, agent_definition, scenario
    ):
        hosted = _hosted_run(run_test, agent_definition)
        HostedHarnessJob._base_manager.filter(test_execution=hosted).update(
            deleted=True
        )
        unstarted = _text_call(hosted, scenario, CallExecution.CallStatus.PENDING)
        _backdate(unstarted, created_minutes=130)
        running = _text_call(hosted, scenario, CallExecution.CallStatus.ONGOING)
        _backdate(running, created_minutes=40, started_minutes=40)

        monitor_chat_timeout_call_executions._original_func()

        unstarted.refresh_from_db()
        running.refresh_from_db()
        assert unstarted.status == CallExecution.CallStatus.PENDING
        assert running.status == CallExecution.CallStatus.ONGOING
        mock_monitor.assert_not_called()

    def test_unstarted_rows_of_a_hosted_run_without_their_marker_are_left_alone(
        self, mock_monitor, run_test, agent_definition, scenario
    ):
        # A rerun cleared the row's metadata; the run is still hosted.
        hosted = _hosted_run(run_test, agent_definition)
        row = _text_call(hosted, scenario, CallExecution.CallStatus.PENDING)
        _backdate(row, created_minutes=130)

        monitor_chat_timeout_call_executions._original_func()

        row.refresh_from_db()
        assert row.status == CallExecution.CallStatus.PENDING
        mock_monitor.assert_not_called()

    def test_queued_prompt_chat_is_never_closed_as_abandoned(
        self, mock_monitor, organization, workspace, scenario
    ):
        prompt_run = RunTest.objects.create(
            name="Prompt chat run",
            organization=organization,
            workspace=workspace,
            source_type=RunTest.SourceTypes.PROMPT,
        )
        execution = TestExecution.objects.create(
            run_test=prompt_run,
            status=TestExecution.ExecutionStatus.RUNNING,
            total_scenarios=1,
            total_calls=1,
        )
        queued = _text_call(
            execution,
            scenario,
            CallExecution.CallStatus.REGISTERED,
            call_metadata={"source_type": "prompt"},
        )
        _backdate(queued, created_minutes=130)

        monitor_chat_timeout_call_executions._original_func()

        queued.refresh_from_db()
        assert queued.status == CallExecution.CallStatus.REGISTERED
        mock_monitor.assert_not_called()

    def test_unstarted_rows_of_a_stopping_run_are_left_for_the_stop(
        self, mock_monitor, test_execution, scenario
    ):
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.CANCELLING
        )
        row = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(row, created_minutes=130)

        monitor_chat_timeout_call_executions._original_func()

        row.refresh_from_db()
        assert row.status == CallExecution.CallStatus.PENDING
        mock_monitor.assert_not_called()

    def test_a_stranded_retry_claim_is_restored_to_its_failed_start(
        self, mock_monitor, test_execution, scenario
    ):
        from simulate.views.chat_simulation import _is_retryable_failed_start

        claim = _stranded_retry_claim(
            test_execution, scenario, created_minutes=30, started_minutes=16
        )

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=claim.id)
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.started_at is None
        assert call.completed_at is None
        assert call.ended_reason == "provider down"
        assert call.ended_at == claim.ended_at
        assert _is_retryable_failed_start(call)
        mock_monitor.assert_called_once_with(args=(str(test_execution.id),))

    def test_a_retry_claim_younger_than_the_claim_timeout_is_kept(
        self, mock_monitor, test_execution, scenario
    ):
        claim = _stranded_retry_claim(
            test_execution, scenario, created_minutes=30, started_minutes=10
        )

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=claim.id)
        assert call.status == CallExecution.CallStatus.PENDING
        assert call.started_at == claim.started_at
        assert call.ended_at == claim.ended_at
        mock_monitor.assert_not_called()

    def test_a_retry_claim_with_a_message_since_its_start_is_kept(
        self, mock_monitor, test_execution, scenario, organization, workspace
    ):
        claim = _stranded_retry_claim(
            test_execution, scenario, created_minutes=30, started_minutes=20
        )
        ChatMessageModel.objects.create(
            call_execution=claim,
            role=ChatRole.USER,
            messages=["hello"],
            content=[{"role": "user", "content": "hello"}],
            session_id="test-session-123",
            organization=organization,
            workspace=workspace,
        )

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=claim.id)
        assert call.status == CallExecution.CallStatus.PENDING
        assert call.started_at == claim.started_at
        mock_monitor.assert_not_called()

    def test_a_stale_first_start_claim_is_not_restored(
        self, mock_monitor, test_execution, scenario
    ):
        # A first initiate's claim keeps no failure end: nothing to put back.
        claim = _text_call(test_execution, scenario, CallExecution.CallStatus.PENDING)
        _backdate(claim, created_minutes=30, started_minutes=20)
        claim.refresh_from_db()

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=claim.id)
        assert call.status == CallExecution.CallStatus.PENDING
        assert call.started_at == claim.started_at
        assert call.ended_at is None
        mock_monitor.assert_not_called()

    def test_the_abandoned_pass_keeps_a_restored_claims_failure_reason(
        self, mock_monitor, test_execution, scenario
    ):
        claim = _stranded_retry_claim(
            test_execution, scenario, created_minutes=130, started_minutes=125
        )
        unstarted = _text_call(
            test_execution, scenario, CallExecution.CallStatus.PENDING
        )
        _backdate(unstarted, created_minutes=130)

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=claim.id)
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.ended_reason == "provider down"
        assert call.ended_at == claim.ended_at
        assert call.completed_at is None
        assert call.started_at is None
        # The same sweep's abandoned pass still closed the run's other row.
        unstarted.refresh_from_db()
        assert unstarted.status == CallExecution.CallStatus.FAILED
        assert "never started" in unstarted.ended_reason
        mock_monitor.assert_called_with(args=(str(test_execution.id),))

    def test_a_restored_claim_no_longer_holds_its_quiet_run_open(
        self, mock_monitor, test_execution, scenario
    ):
        # Accepted: the restore clears the claim's start, as its own release
        # would, so a run quiet for two hours before the retry has its other
        # never-started rows closed in the same sweep.
        claim = _stranded_retry_claim(
            test_execution, scenario, created_minutes=180, started_minutes=16
        )
        unstarted = _text_call(
            test_execution, scenario, CallExecution.CallStatus.PENDING
        )
        _backdate(unstarted, created_minutes=180)

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=claim.id)
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.ended_reason == "provider down"
        assert call.completed_at is None
        unstarted.refresh_from_db()
        assert unstarted.status == CallExecution.CallStatus.FAILED
        assert unstarted.completed_at is not None
        mock_monitor.assert_called_with(args=(str(test_execution.id),))

    def test_a_stranded_retry_claim_of_an_externally_driven_chat_is_kept(
        self, mock_monitor, test_execution, run_test, scenario, agent_definition
    ):
        # An ALK call or a hosted run's call is closed by its own runner.
        alk = _stranded_retry_claim(
            test_execution, scenario, created_minutes=30, started_minutes=16
        )
        CallExecution.objects.filter(id=alk.id).update(
            call_metadata={"external_runner": "alk"}
        )
        hosted = _stranded_retry_claim(
            _hosted_run(run_test, agent_definition),
            scenario,
            created_minutes=30,
            started_minutes=16,
        )

        monitor_chat_timeout_call_executions._original_func()

        for claim in (alk, hosted):
            call = CallExecution.objects.get(id=claim.id)
            assert call.status == CallExecution.CallStatus.PENDING
            assert call.started_at == claim.started_at
        mock_monitor.assert_not_called()

    def test_messages_from_before_the_retry_claim_do_not_keep_it(
        self, mock_monitor, test_execution, scenario, organization, workspace
    ):
        # An attempt before a rerun left its messages; they predate the claim.
        claim = _stranded_retry_claim(
            test_execution, scenario, created_minutes=30, started_minutes=16
        )
        message = ChatMessageModel.objects.create(
            call_execution=claim,
            role=ChatRole.USER,
            messages=["hello"],
            content=[{"role": "user", "content": "hello"}],
            session_id="test-session-123",
            organization=organization,
            workspace=workspace,
        )
        ChatMessageModel.objects.filter(id=message.id).update(
            created_at=timezone.now() - timedelta(minutes=20)
        )

        monitor_chat_timeout_call_executions._original_func()

        call = CallExecution.objects.get(id=claim.id)
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.started_at is None
        assert call.ended_reason == "provider down"
        mock_monitor.assert_called_once_with(args=(str(test_execution.id),))


# ============================================================================
# Tests for TestExecutor._deduct_call_cost
# ============================================================================


@pytest.mark.integration
class TestDeductCallCost:
    """Tests for the TestExecutor._deduct_call_cost static method."""

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_deduct_cost_for_text_call(
        self,
        mock_deduct_cost,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Should deduct cost for TEXT (chat) calls based on turns."""
        from simulate.services.test_executor import TestExecutor

        # Setup - create some chat messages with required fields
        ChatMessageModel.objects.create(
            call_execution=ongoing_call_execution,
            role=ChatMessageModel.RoleChoices.USER,
            messages=["Hello"],
            latency_ms=100,
            organization=organization,
            workspace=workspace,
            session_id="test-session-123",
        )
        ChatMessageModel.objects.create(
            call_execution=ongoing_call_execution,
            role=ChatMessageModel.RoleChoices.ASSISTANT,
            messages=["Hi there!"],
            latency_ms=150,
            organization=organization,
            workspace=workspace,
            session_id="test-session-123",
        )
        ChatMessageModel.objects.create(
            call_execution=ongoing_call_execution,
            role=ChatMessageModel.RoleChoices.USER,
            messages=["How are you?"],
            latency_ms=120,
            organization=organization,
            workspace=workspace,
            session_id="test-session-123",
        )

        # Execute
        TestExecutor._deduct_call_cost(ongoing_call_execution)

        # Assert
        mock_deduct_cost.assert_called_once()
        call_kwargs = mock_deduct_cost.call_args.kwargs

        assert call_kwargs["api_call_type"] == "text_call"
        assert call_kwargs["source"] == "text_call"
        assert call_kwargs["organization"] == organization

        # Verify config has correct structure
        config = call_kwargs["config"]
        assert "call_execution_id" in config
        assert "no_of_agent_turns" in config
        assert config["no_of_agent_turns"] == 2  # 2 USER messages
        assert config["default_value"] == "0.005"
        assert config["source"] == "text_call"

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_deduct_cost_for_voice_call(
        self,
        mock_deduct_cost,
        test_execution,
        scenario,
        organization,
        workspace,
    ):
        """Should deduct cost for VOICE calls based on duration."""
        from simulate.services.test_executor import TestExecutor

        # Setup - create a voice call execution
        voice_call_execution = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            duration_seconds=120,  # 2 minutes
            service_provider_call_id="vapi-123",
            recording_url="https://example.com/recording.mp3",
        )

        # Execute
        emitted = []
        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            TestExecutor._deduct_call_cost(voice_call_execution)

        # Assert
        mock_deduct_cost.assert_called_once()
        call_kwargs = mock_deduct_cost.call_args.kwargs

        assert call_kwargs["api_call_type"] == "voice_call"
        assert call_kwargs["source"] == "voice_call"
        assert call_kwargs["organization"] == organization

        # Verify config has correct structure
        config = call_kwargs["config"]
        assert "call_execution_id" in config
        assert config["duration_seconds"] == 120
        assert "duration_minutes" in config
        assert config["service_provider_call_id"] == "vapi-123"
        assert config["source"] == "voice_call"
        voice_events = [e for e in emitted if e.event_type == "voice_call"]
        assert len(voice_events) == 1
        assert voice_events[0].properties["workspace_id"] == str(
            voice_call_execution.test_execution.run_test.workspace_id
        )

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_deduct_cost_config_is_json_serializable(
        self,
        mock_deduct_cost,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Config dict should be JSON serializable (no Decimal or method objects)."""
        import json

        from simulate.services.test_executor import TestExecutor

        # Setup - create some chat messages with required fields
        ChatMessageModel.objects.create(
            call_execution=ongoing_call_execution,
            role=ChatMessageModel.RoleChoices.USER,
            messages=["Test message"],
            latency_ms=100,
            organization=organization,
            workspace=workspace,
            session_id="test-session-123",
        )

        # Execute
        TestExecutor._deduct_call_cost(ongoing_call_execution)

        # Assert - config should be JSON serializable
        call_kwargs = mock_deduct_cost.call_args.kwargs
        config = call_kwargs["config"]

        # This should not raise TypeError
        try:
            json.dumps(config)
        except TypeError as e:
            pytest.fail(f"Config is not JSON serializable: {e}")

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_deduct_cost_voice_call_config_is_json_serializable(
        self,
        mock_deduct_cost,
        test_execution,
        scenario,
        organization,
        workspace,
    ):
        """Voice call config dict should be JSON serializable."""
        import json

        from simulate.services.test_executor import TestExecutor

        # Setup - create a voice call execution
        voice_call_execution = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            duration_seconds=300,  # 5 minutes
            service_provider_call_id="vapi-456",
        )

        # Execute
        TestExecutor._deduct_call_cost(voice_call_execution)

        # Assert - config should be JSON serializable
        call_kwargs = mock_deduct_cost.call_args.kwargs
        config = call_kwargs["config"]

        # This should not raise TypeError
        try:
            json.dumps(config)
        except TypeError as e:
            pytest.fail(f"Voice call config is not JSON serializable: {e}")

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_deduct_cost_handles_zero_duration(
        self,
        mock_deduct_cost,
        test_execution,
        scenario,
        organization,
        workspace,
    ):
        """Should handle voice calls with zero duration gracefully."""
        from simulate.services.test_executor import TestExecutor

        # Setup - create a voice call with zero duration
        voice_call_execution = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            duration_seconds=0,
            service_provider_call_id="vapi-789",
        )

        # Execute - should not raise
        TestExecutor._deduct_call_cost(voice_call_execution)

        # Assert
        mock_deduct_cost.assert_called_once()
        config = mock_deduct_cost.call_args.kwargs["config"]
        assert config["duration_seconds"] == 0

    def test_deduct_cost_is_static_method(self):
        """_deduct_call_cost should be callable without instance."""
        from simulate.services.test_executor import TestExecutor

        # This should not raise - proves it's a static method
        assert callable(TestExecutor._deduct_call_cost)
        # Verify it doesn't require self
        import inspect

        sig = inspect.signature(TestExecutor._deduct_call_cost)
        params = list(sig.parameters.keys())
        assert "self" not in params
        assert "call_execution" in params

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_deduct_cost_handles_exception_gracefully(
        self,
        mock_deduct_cost,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Should handle exceptions without raising (not break call flow)."""
        from simulate.services.test_executor import TestExecutor

        # Setup - make deduct_cost_for_request raise an exception
        mock_deduct_cost.side_effect = Exception("Database error")

        # Execute - should not raise
        TestExecutor._deduct_call_cost(ongoing_call_execution)

        # Assert - function completed without raising


# ============================================================================
# Tests for store_chat_messages with cost deduction
# ============================================================================


@pytest.mark.integration
class TestStoreChatMessagesWithCostDeduction:
    """Tests for cost deduction integration in store_chat_messages."""

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    @patch("simulate.tasks.chat_sim._aggregate_chat_metrics")
    @patch("simulate.services.test_executor.TestExecutor._deduct_call_cost")
    def test_cost_deducted_when_chat_ends(
        self,
        mock_deduct_cost,
        mock_aggregate,
        mock_eval_task,
        mock_monitor_task,
        mock_close_connections,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Cost should be deducted when chat ends."""
        # Setup
        input_messages = [ChatMessage(role=ChatRole.USER, content="Goodbye")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")]

        # Execute
        store_chat_messages(
            call_execution_id=str(ongoing_call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=True,  # Chat ended
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
        )

        # Assert - cost deduction was called
        mock_deduct_cost.assert_called_once()
        mock_monitor_task.assert_called_once()
        # Verify it was called with the call_execution
        call_args = mock_deduct_cost.call_args
        assert call_args[0][0].id == ongoing_call_execution.id

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    @patch("simulate.services.test_executor.TestExecutor._deduct_call_cost")
    def test_cost_not_deducted_when_chat_continues(
        self,
        mock_deduct_cost,
        mock_eval_task,
        mock_close_connections,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Cost should NOT be deducted when chat is still ongoing."""
        # Setup
        input_messages = [ChatMessage(role=ChatRole.USER, content="Hello")]
        output_messages = [ChatMessage(role=ChatRole.ASSISTANT, content="Hi!")]

        # Execute
        store_chat_messages(
            call_execution_id=str(ongoing_call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=input_messages,
            output_messages=output_messages,
            chat_ended=False,  # Chat NOT ended
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
        )

        # Assert - cost deduction was NOT called
        mock_deduct_cost.assert_not_called()


# ============================================================================
# Chat-ended store fenced on its attempt's own start
# ============================================================================


def _runner_round_trip(value):
    """``value`` as the drop-in Temporal runner hands it to the worker."""
    import json

    return json.loads(json.dumps(value, default=str))


def _micros_since_epoch(moment):
    return (moment - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)


def _carrying(start, form):
    """Store metrics carrying ``start`` in one of the forms a worker may read."""
    if form == "sent":
        return _runner_round_trip(chat_store_metrics({"input_tokens": 3}, start))
    if form == "datetime":
        value = start
    elif form == "datetime_string":
        value = str(start)
    elif form == "iso":
        value = start.isoformat()
    else:
        value = str(_micros_since_epoch(start))
    return {"input_tokens": 3, CHAT_STORE_ATTEMPT_START_KEY: value}


START_FORMS = ["sent", "datetime", "datetime_string", "iso", "digits"]


@pytest.fixture
def store_effects():
    """The chat-ended store's aggregate, charge, eval dispatch and monitor
    dispatch."""
    with (
        patch("tfc.temporal.drop_in.decorator.close_old_connections"),
        patch("simulate.tasks.chat_sim.notify_simulation_update"),
        patch("simulate.tasks.chat_sim._aggregate_chat_metrics") as aggregate,
        patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct,
        patch(
            "simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async"
        ) as evals,
        patch(
            "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
        ) as monitor,
    ):
        yield SimpleNamespace(
            aggregate=aggregate, deduct=deduct, evals=evals, monitor=monitor
        )


@pytest.mark.integration
class TestChatEndedStoreFence:
    """A chat-ended store that carries its attempt's start completes, charges
    and evaluates the call only while the call still holds that start and is
    ANALYZING. A store without it (an older sender's) behaves as before."""

    def _set_call(self, call, *, started_at, status):
        CallExecution.objects.filter(id=call.id).update(
            started_at=started_at, status=status
        )
        call.refresh_from_db()

    def _store(self, call, organization, workspace, metrics):
        return store_chat_messages(
            call_execution_id=str(call.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=[ChatMessage(role=ChatRole.USER, content="Goodbye")],
            output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")],
            chat_ended=True,
            chat_session_id="test-session-123",
            create_timestamp=timezone.now(),
            metrics=metrics,
        )

    def _assert_completed(self, call, effects):
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.ended_at is not None
        assert call.call_metadata.get("eval_started") is True
        effects.deduct.assert_called_once()
        effects.evals.assert_called_once()
        effects.monitor.assert_called_once()

    def _assert_untouched(self, call, effects, *, started_at, status):
        call.refresh_from_db()
        assert call.status == status
        assert call.started_at == started_at
        assert call.ended_at is None
        assert not call.call_metadata.get("eval_started")
        # The check runs before the aggregate (and its CSAT evaluation).
        effects.aggregate.assert_not_called()
        effects.deduct.assert_not_called()
        effects.evals.assert_not_called()
        effects.monitor.assert_not_called()

    @pytest.mark.parametrize("form", START_FORMS)
    def test_the_own_attempt_store_completes_the_call(
        self, form, store_effects, ongoing_call_execution, organization, workspace
    ):
        own_start = timezone.now() - timedelta(minutes=5)
        self._set_call(
            ongoing_call_execution,
            started_at=own_start,
            status=CallExecution.CallStatus.ANALYZING,
        )

        def aggregated(call):
            call.conversation_metrics_data = {"turn_count": 1}
            call.overall_score = 4.0

        store_effects.aggregate.side_effect = aggregated

        result = self._store(
            ongoing_call_execution,
            organization,
            workspace,
            _carrying(own_start, form),
        )

        assert result is True
        self._assert_completed(ongoing_call_execution, store_effects)
        assert ongoing_call_execution.duration_seconds >= 5 * 60
        # The conditional completion also writes the aggregated metrics.
        assert ongoing_call_execution.conversation_metrics_data == {"turn_count": 1}
        assert ongoing_call_execution.overall_score == 4.0

    @pytest.mark.parametrize(
        "status",
        [CallExecution.CallStatus.ONGOING, CallExecution.CallStatus.ANALYZING],
    )
    @pytest.mark.parametrize("form", START_FORMS)
    def test_a_store_of_a_call_started_again_writes_nothing(
        self,
        form,
        status,
        store_effects,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        # Another attempt started the call again after this attempt's
        # chat-ended send (and may have ended its own chat since).
        own_start = timezone.now() - timedelta(minutes=5)
        other_start = own_start + timedelta(minutes=1)
        self._set_call(ongoing_call_execution, started_at=other_start, status=status)

        result = self._store(
            ongoing_call_execution,
            organization,
            workspace,
            _carrying(own_start, form),
        )

        assert result is True
        self._assert_untouched(
            ongoing_call_execution,
            store_effects,
            started_at=other_start,
            status=status,
        )

    @pytest.mark.parametrize("form", START_FORMS)
    def test_a_store_of_a_call_cancelled_meanwhile_writes_nothing(
        self, form, store_effects, ongoing_call_execution, organization, workspace
    ):
        own_start = timezone.now() - timedelta(minutes=5)
        self._set_call(
            ongoing_call_execution,
            started_at=own_start,
            status=CallExecution.CallStatus.CANCELLED,
        )

        result = self._store(
            ongoing_call_execution,
            organization,
            workspace,
            _carrying(own_start, form),
        )

        assert result is True
        self._assert_untouched(
            ongoing_call_execution,
            store_effects,
            started_at=own_start,
            status=CallExecution.CallStatus.CANCELLED,
        )

    @pytest.mark.parametrize("taken_by", ["cancel", "restart"])
    def test_a_call_taken_during_the_store_is_not_completed_or_charged(
        self, taken_by, store_effects, ongoing_call_execution, organization, workspace
    ):
        # The call is cancelled, or started again by another attempt, after
        # the store's check, while the aggregate (its CSAT evaluation) runs:
        # the completion is a conditional write made before the charge, so
        # the other outcome stands and nothing is charged or evaluated.
        own_start = timezone.now() - timedelta(minutes=5)
        other_start = own_start + timedelta(minutes=1)
        self._set_call(
            ongoing_call_execution,
            started_at=own_start,
            status=CallExecution.CallStatus.ANALYZING,
        )
        if taken_by == "cancel":
            taken = {
                "started_at": own_start,
                "status": CallExecution.CallStatus.CANCELLED,
            }
        else:
            taken = {
                "started_at": other_start,
                "status": CallExecution.CallStatus.ONGOING,
            }

        def taken_meanwhile(*args, **kwargs):
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(**taken)

        store_effects.aggregate.side_effect = taken_meanwhile

        result = self._store(
            ongoing_call_execution,
            organization,
            workspace,
            _carrying(own_start, "sent"),
        )

        assert result is True
        store_effects.aggregate.assert_called_once()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == taken["status"]
        assert ongoing_call_execution.started_at == taken["started_at"]
        assert ongoing_call_execution.ended_at is None
        assert not ongoing_call_execution.call_metadata.get("eval_started")
        store_effects.deduct.assert_not_called()
        store_effects.evals.assert_not_called()
        store_effects.monitor.assert_not_called()

    @pytest.mark.parametrize(
        "metrics",
        [None, {"input_tokens": 3, "output_tokens": 4}],
        ids=["no_metrics", "metrics_without_start"],
    )
    def test_a_store_without_a_start_completes_as_before(
        self, metrics, store_effects, ongoing_call_execution, organization, workspace
    ):
        # An older sender's payload carries no start: the store completes,
        # charges and evaluates the call unfenced, as it did before, even a
        # call cancelled meanwhile.
        own_start = timezone.now() - timedelta(minutes=5)
        self._set_call(
            ongoing_call_execution,
            started_at=own_start,
            status=CallExecution.CallStatus.CANCELLED,
        )

        result = self._store(ongoing_call_execution, organization, workspace, metrics)

        assert result is True
        self._assert_completed(ongoing_call_execution, store_effects)

    def test_an_unreadable_start_is_read_as_none(
        self, store_effects, ongoing_call_execution, organization, workspace
    ):
        own_start = timezone.now() - timedelta(minutes=5)
        self._set_call(
            ongoing_call_execution,
            started_at=own_start,
            status=CallExecution.CallStatus.CANCELLED,
        )
        metrics = {CHAT_STORE_ATTEMPT_START_KEY: "not a time"}

        assert _attempt_start_from_metrics(metrics) is None
        self._store(ongoing_call_execution, organization, workspace, metrics)

        self._assert_completed(ongoing_call_execution, store_effects)

    def test_the_carried_start_leaves_token_counts_as_without_it(
        self, store_effects, ongoing_call_execution, organization, workspace
    ):
        # The token and latency reads (the only metrics reads a worker
        # without the fence makes) see a payload carrying only the start as
        # one without metrics.
        def stored_counts(metrics):
            stored = ChatMessageModel.objects.filter(
                call_execution=ongoing_call_execution
            )
            stored.delete()
            store_chat_messages(
                call_execution_id=str(ongoing_call_execution.id),
                organization_id=str(organization.id),
                workspace_id=str(workspace.id),
                input_messages=[ChatMessage(role=ChatRole.USER, content="Hi")],
                output_messages=[
                    ChatMessage(role=ChatRole.ASSISTANT, content="Hello there")
                ],
                chat_ended=False,
                chat_session_id="test-session-123",
                create_timestamp=timezone.now(),
                metrics=metrics,
            )
            return sorted(stored.values_list("role", "tokens", "latency_ms"))

        carried = _runner_round_trip(chat_store_metrics(None, timezone.now()))

        assert set(carried) == {CHAT_STORE_ATTEMPT_START_KEY}
        assert stored_counts(carried) == stored_counts(None)

    def test_carrying_the_start_keeps_the_callers_metrics(self):
        own_start = timezone.now()
        metrics = {"input_tokens": 3, "latency_ms": None}

        carried = chat_store_metrics(metrics, own_start)

        assert metrics == {"input_tokens": 3, "latency_ms": None}
        assert carried == {
            "input_tokens": 3,
            "latency_ms": None,
            CHAT_STORE_ATTEMPT_START_KEY: _micros_since_epoch(own_start),
        }
        assert _attempt_start_from_metrics(_runner_round_trip(carried)) == own_start
        assert chat_store_metrics(metrics, None) is metrics
        assert chat_store_metrics(metrics, own_start.replace(tzinfo=None)) is metrics

    @pytest.mark.parametrize("store_sync", [False, True], ids=["async", "sync"])
    @pytest.mark.parametrize("chat_ends", [True, False], ids=["ended", "ongoing"])
    @patch("simulate.services.chat_sim.ChatServiceManager")
    def test_a_send_carries_its_own_start_only_when_it_ends_the_chat(
        self,
        mock_chat_service_manager,
        chat_ends,
        store_sync,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        own_start = timezone.now() - timedelta(minutes=5)
        self._set_call(
            ongoing_call_execution,
            started_at=own_start,
            status=CallExecution.CallStatus.ONGOING,
        )
        service = MagicMock()
        mock_chat_service_manager.return_value = service
        input_messages = [ChatMessage(role=ChatRole.USER, content="Goodbye")]
        service.get_session.return_value = GetSessionResult(
            success=True,
            session_id="test-session-123",
            name="Test Session",
            status="active",
            assistant_id="asst-123",
            messages=[],
        )
        service.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=input_messages,
            output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")],
            message_id="msg-123",
            has_chat_ended=chat_ends,
        )
        metrics = {"latency": 250}

        if store_sync:
            with patch("simulate.tasks.chat_sim.store_chat_messages") as store:
                send_message_to_chat(
                    ongoing_call_execution,
                    organization,
                    workspace,
                    input_messages,
                    metrics=metrics,
                    store_sync=True,
                )
            sent = store.call_args.args
        else:
            with patch(
                "simulate.tasks.chat_sim.store_chat_messages.apply_async"
            ) as store:
                send_message_to_chat(
                    ongoing_call_execution,
                    organization,
                    workspace,
                    input_messages,
                    metrics=metrics,
                )
            sent = store.call_args.kwargs["args"]

        store.assert_called_once()
        assert len(sent) == 9
        assert sent[5] is chat_ends
        assert metrics == {"latency": 250}
        if chat_ends:
            assert sent[8] == {
                "latency": 250,
                CHAT_STORE_ATTEMPT_START_KEY: _micros_since_epoch(own_start),
            }
            assert _attempt_start_from_metrics(_runner_round_trip(sent[8])) == own_start
        else:
            assert sent[8] is metrics


# ============================================================================
# TEXT_CALL usage events: one per completed chat attempt
# ============================================================================


requires_ee_usage = pytest.mark.skipif(
    not has_ee("ee.usage"), reason="usage events ship with ee.usage"
)


@pytest.fixture
def usage_events(monkeypatch):
    """The usage events emitted, captured instead of sent to Redis."""
    from ee.usage.services import emitter

    events = []
    monkeypatch.setattr(emitter, "emit", events.append)
    return events


def _text_call_events(events):
    return [event for event in events if event.event_type == "text_call"]


def _token_total(call_execution):
    """The tokens of every stored message of the call: what one attempt is
    charged when it stored them all."""
    return (
        ChatMessageModel.objects.filter(call_execution=call_execution).aggregate(
            total=Sum("tokens")
        )["total"]
        or 0
    )


def _store_message(call_execution, organization, workspace, *, tokens, at=None):
    """A stored chat message; ``at`` rewrites its insert-time ``created_at``."""
    message = ChatMessageModel.objects.create(
        call_execution=call_execution,
        role=ChatMessageModel.RoleChoices.USER,
        messages=["Hello"],
        organization=organization,
        workspace=workspace,
        session_id="test-session-123",
        tokens=tokens,
    )
    if at is not None:
        ChatMessageModel.objects.filter(id=message.id).update(created_at=at)
    return message


def _seed_billed_watermark(call_execution, tokens):
    """The billed-tokens watermark an earlier attempt's charge left on the call."""
    metadata = dict(
        CallExecution.objects.values_list("call_metadata", flat=True).get(
            id=call_execution.id
        )
        or {}
    )
    metadata[TEXT_CALL_BILLED_TOKENS_KEY] = tokens
    CallExecution.objects.filter(id=call_execution.id).update(call_metadata=metadata)
    call_execution.call_metadata = metadata


def _assert_attempt_event_id(text_calls, call_execution, *, watermark: int = 0):
    """Every event emitted for the attempt carries the attempt's one id."""
    call_execution.refresh_from_db()
    expected = text_call_usage_event_id(call_execution, watermark=watermark)
    assert text_calls
    assert {event.event_id for event in text_calls} == {expected}


@pytest.mark.unit
class TestTextCallUsageEventIdKey:
    """The id depends only on the call and the instant its attempt started."""

    START = datetime(2026, 12, 2, 9, 30, 0, 123456, tzinfo=UTC)

    @staticmethod
    def _id(call_id, started_at):
        return text_call_usage_event_id(
            SimpleNamespace(id=call_id, started_at=started_at)
        )

    def test_the_same_instant_in_two_offsets_gives_one_id(self):
        call_id = uuid.uuid4()
        elsewhere = self.START.astimezone(dt_timezone(timedelta(hours=5, minutes=30)))

        event_id = self._id(call_id, self.START)

        assert event_id == self._id(call_id, elsewhere)
        assert uuid.UUID(event_id).version == 5

    def test_a_naive_start_is_read_as_utc(self):
        call_id = uuid.uuid4()
        naive = self.START.replace(tzinfo=None)

        assert self._id(call_id, naive) == self._id(call_id, self.START)

    def test_one_microsecond_later_is_another_attempt(self):
        call_id = uuid.uuid4()

        assert self._id(call_id, self.START) != self._id(
            call_id, self.START + timedelta(microseconds=1)
        )

    def test_another_call_at_the_same_instant_has_another_id(self):
        assert self._id(uuid.uuid4(), self.START) != self._id(uuid.uuid4(), self.START)

    @pytest.mark.parametrize("started_at", [None, "2026-12-02T09:30:00.123456Z"])
    def test_without_a_start_datetime_the_fallback_id_is_stable(self, started_at):
        """Keyed on the call and a fixed marker, so every emit for the attempt
        still shares one id."""
        call_id = uuid.uuid4()

        event_id = self._id(call_id, started_at)

        assert uuid.UUID(event_id).version == 5
        assert event_id == self._id(call_id, started_at)
        assert event_id == self._id(call_id, None)
        assert event_id != self._id(call_id, self.START)
        assert event_id != self._id(uuid.uuid4(), started_at)


@pytest.mark.integration
@requires_ee_usage
class TestPromptChatTextCallUsageEvent:
    """One TEXT_CALL event per prompt-chat attempt. A completed chat is charged
    by TestExecutor._deduct_call_cost (chat-ended store or finalize step); a
    failed, stopped or store-errored chat by run_single_prompt_chat, for the
    tokens used so far, only when that charge was not emitted. No tokens, no
    event."""

    @pytest.fixture
    def usage_allowed(self):
        with patch(
            "ee.usage.services.metering.check_usage",
            return_value=MagicMock(allowed=True),
        ) as check:
            yield check

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_completed_prompt_chat_emits_one_text_call_event(
        self,
        mock_initiate,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        from simulate.services.test_executor import TestExecutor

        def complete(*, call_execution, **_):
            ChatMessageModel.objects.create(
                call_execution=call_execution,
                role=ChatMessageModel.RoleChoices.USER,
                messages=["Hello"],
                latency_ms=100,
                organization=organization,
                workspace=workspace,
                session_id="test-session-123",
                tokens=42,
            )
            # What the chat-ended store and the finalize step both do.
            TestExecutor._deduct_call_cost(call_execution, attempt_messages_only=True)
            return True

        mock_conversation.side_effect = complete

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        mock_conversation.assert_called_once()
        mock_deduct_cost.assert_called_once()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 42
        assert text_calls[0].properties["source"] == "simulate"
        assert text_calls[0].properties["source_id"] == str(ongoing_call_execution.id)
        assert text_calls[0].properties["total_tokens"] == 42
        assert text_calls[0].properties["outcome"] == "completed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_failed_prompt_chat_without_tokens_emits_no_text_call_event(
        self,
        mock_initiate,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
    ):
        """A failed conversation that stored no tokens has no usage to charge:
        an amount of 0 is not sent."""

        def fail(*, call_execution, **_):
            # What run_prompt_based_conversation does when the conversation errors.
            call_execution.status = CallExecution.CallStatus.FAILED
            call_execution.ended_reason = "agent error"
            call_execution.ended_at = timezone.now()
            call_execution.save(update_fields=["status", "ended_reason", "ended_at"])
            return False

        mock_conversation.side_effect = fail

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        usage_allowed.assert_called_once()
        mock_conversation.assert_called_once()
        mock_deduct_cost.assert_not_called()
        assert _token_total(ongoing_call_execution) == 0
        assert _text_call_events(usage_events) == []

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch(
        "simulate.services.chat_sim.initiate_chat",
        side_effect=Exception("Error initiating chat: session create failed"),
    )
    def test_initiate_chat_failure_before_any_message_emits_no_text_call_event(
        self,
        mock_initiate,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
    ):
        """The attempt fails before any message is stored: no tokens, no event."""
        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_called_once()
        mock_conversation.assert_not_called()
        mock_deduct_cost.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.FAILED
        assert _token_total(ongoing_call_execution) == 0
        assert _text_call_events(usage_events) == []

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_store_error_after_the_charge_emits_no_second_text_call_event(
        self,
        mock_initiate,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """The chat-ended store charges the call, then fails before it sets
        COMPLETED: the call stays ANALYZING, as after a store that failed
        before its charge, yet the charge was recorded in this attempt, so no
        partial charge follows."""
        from simulate.services.test_executor import TestExecutor

        def charge_then_fail(*, call_execution, **_):
            ChatMessageModel.objects.create(
                call_execution=call_execution,
                role=ChatMessageModel.RoleChoices.USER,
                messages=["Hello"],
                organization=organization,
                workspace=workspace,
                session_id="test-session-123",
                tokens=42,
            )
            call_execution.status = CallExecution.CallStatus.ANALYZING
            call_execution.save(update_fields=["status"])
            TestExecutor._deduct_call_cost(call_execution, attempt_messages_only=True)
            return True

        mock_conversation.side_effect = charge_then_fail

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        mock_deduct_cost.assert_called_once()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ANALYZING
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 42
        assert text_calls[0].properties["outcome"] == "completed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_a_charge_this_attempt_did_not_see_shares_its_event_id(
        self,
        mock_initiate,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """A completed charge made outside this attempt's record (another
        process, a dispatched store) moved the billed-tokens watermark, so
        the partial charge finds nothing left to bill: the tokens are sent
        once."""
        from simulate.services.test_executor import TestExecutor

        def charge_elsewhere(*, call_execution, **_):
            ChatMessageModel.objects.create(
                call_execution=call_execution,
                role=ChatMessageModel.RoleChoices.USER,
                messages=["Hello"],
                organization=organization,
                workspace=workspace,
                session_id="test-session-123",
                tokens=42,
            )
            call_execution.status = CallExecution.CallStatus.ANALYZING
            call_execution.save(update_fields=["status"])
            # An empty context: the attempt's emission record is not visible.
            contextvars.Context().run(
                TestExecutor._deduct_call_cost,
                call_execution,
                attempt_messages_only=True,
            )
            return True

        mock_conversation.side_effect = charge_elsewhere

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].properties["outcome"] == "completed"
        assert text_calls[0].amount == 42
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    @pytest.fixture
    def conversation(self, usage_allowed):
        """run_single_prompt_chat over the real conversation loop, the real
        chat-ended store and the real finalize step. Stand-ins: the agent under
        test (the prompt adapter), the simulator's chat service, initiate_chat
        (the fixture call is already ONGOING with a session id), the legacy
        charge write, and the side tasks (metrics, evals, monitor, notices)."""
        adapter = MagicMock()
        adapter.generate_response.return_value = {
            "content": "How can I help you today?",
            "usage": {"prompt_tokens": 12, "completion_tokens": 7},
            "latency_ms": 80,
        }
        chat_service = MagicMock()
        chat_service.get_session.return_value = GetSessionResult(
            success=True, session_id="test-session-123", messages=[]
        )
        with (
            patch(
                "simulate.services.prompt_based_agent_adapter.create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch(
                "simulate.services.chat_sim._get_chat_service",
                return_value=chat_service,
            ),
            patch("simulate.services.chat_sim.initiate_chat"),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.tasks.chat_sim.notify_simulation_update"),
            patch("simulate.tasks.chat_sim._aggregate_chat_metrics") as store_aggregate,
            patch("simulate.utils.chat_simulation._aggregate_chat_metrics"),
            patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async"),
            patch(
                "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
            ),
            patch(
                "simulate.services.test_executor.deduct_cost_for_request"
            ) as legacy_charge,
            patch("tfc.temporal.drop_in.decorator.close_old_connections"),
        ):
            yield SimpleNamespace(
                adapter=adapter,
                chat_service=chat_service,
                legacy_charge=legacy_charge,
                store_aggregate=store_aggregate,
            )

    @pytest.fixture
    def stored_tokens(self):
        """Each message the store saves counts this many tokens, whichever
        token estimator is installed."""
        with patch(
            "simulate.tasks.chat_sim._calculate_tokens_from_messages", return_value=9
        ):
            yield 9

    @staticmethod
    def _simulator_reply(*, chat_ended=False):
        return SendMessageResult(
            success=True,
            input_messages=[
                ChatMessage(role=ChatRole.USER, content="How can I help you today?")
            ],
            output_messages=[
                ChatMessage(
                    role=ChatRole.ASSISTANT, content="I have a question about my bill."
                )
            ],
            has_chat_ended=chat_ended,
            ended_reason="customer-ended-chat" if chat_ended else None,
        )

    def test_failed_conversation_emits_one_event_for_the_tokens_used(
        self, conversation, stored_tokens, usage_events, ongoing_call_execution
    ):
        """The agent errors on the second turn: the call is FAILED and charged
        once for the first turn's stored tokens."""
        conversation.adapter.generate_response.side_effect = [
            {"content": "How can I help you today?", "usage": {}, "latency_ms": 80},
            RuntimeError("agent error"),
        ]
        conversation.chat_service.send_message.return_value = self._simulator_reply()

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        assert conversation.adapter.generate_response.call_count == 2
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.FAILED
        assert (
            ChatMessageModel.objects.filter(
                call_execution=ongoing_call_execution
            ).count()
            == 2
        )
        tokens = _token_total(ongoing_call_execution)
        assert tokens == 2 * stored_tokens
        conversation.legacy_charge.assert_not_called()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == tokens
        assert text_calls[0].properties["source"] == "simulate"
        assert text_calls[0].properties["source_id"] == str(ongoing_call_execution.id)
        assert text_calls[0].properties["total_tokens"] == tokens
        assert text_calls[0].properties["outcome"] == "failed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    def test_chat_stopped_elsewhere_emits_one_event_for_the_tokens_used(
        self, conversation, stored_tokens, usage_events, ongoing_call_execution
    ):
        """The call is cancelled from elsewhere during the first turn: the
        loop stops at its status check and the call is charged once for the
        tokens stored so far."""

        def reply_while_stopped(**_):
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED
            )
            return self._simulator_reply()

        conversation.chat_service.send_message.side_effect = reply_while_stopped

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        assert conversation.adapter.generate_response.call_count == 1
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.CANCELLED
        tokens = _token_total(ongoing_call_execution)
        assert tokens == 2 * stored_tokens
        conversation.legacy_charge.assert_not_called()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == tokens
        assert text_calls[0].properties["outcome"] == "stopped"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    def test_store_error_at_chat_end_emits_one_event_for_the_tokens_used(
        self, conversation, stored_tokens, usage_events, ongoing_call_execution
    ):
        """The simulator ends the chat, but the chat-ended store raises after
        saving the messages and before its charge (it swallows the error and
        returns None): the call is charged once, here, for the stored tokens."""
        conversation.store_aggregate.side_effect = RuntimeError(
            "metrics aggregation failed"
        )
        conversation.chat_service.send_message.return_value = self._simulator_reply(
            chat_ended=True
        )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        conversation.store_aggregate.assert_called_once()
        ongoing_call_execution.refresh_from_db()
        # Set before the store; the store never reached COMPLETED.
        assert ongoing_call_execution.status == CallExecution.CallStatus.ANALYZING
        tokens = _token_total(ongoing_call_execution)
        assert tokens == 2 * stored_tokens
        conversation.legacy_charge.assert_not_called()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == tokens
        assert text_calls[0].properties["outcome"] == "store_error"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    def test_chat_ended_by_the_simulator_emits_one_text_call_event(
        self, conversation, stored_tokens, usage_events, ongoing_call_execution
    ):
        """The chat-ended exit: the synchronous store charges the call."""
        conversation.chat_service.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=[
                ChatMessage(role=ChatRole.USER, content="How can I help you today?")
            ],
            output_messages=[
                ChatMessage(role=ChatRole.ASSISTANT, content="All sorted, thanks. Bye!")
            ],
            has_chat_ended=True,
            ended_reason="customer-ended-chat",
        )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        assert conversation.adapter.generate_response.call_count == 1
        ongoing_call_execution.refresh_from_db()
        # The store sets COMPLETED after the charge, so it ran to the end
        # rather than failing silently (it returns None on any error).
        assert ongoing_call_execution.status == CallExecution.CallStatus.COMPLETED
        stored = ChatMessageModel.objects.filter(call_execution=ongoing_call_execution)
        assert stored.count() == 2
        conversation.legacy_charge.assert_called_once()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == _token_total(ongoing_call_execution)
        assert text_calls[0].properties["outcome"] == "completed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    @pytest.mark.parametrize(
        "agent_replies, turns, messages_sent",
        [
            pytest.param(None, 10, 10, id="max_turns"),
            pytest.param(
                ["How can I help you today?", ""], 2, 1, id="empty_agent_reply"
            ),
        ],
    )
    def test_loop_exit_finalize_emits_one_text_call_event(
        self,
        conversation,
        stored_tokens,
        usage_events,
        ongoing_call_execution,
        agent_replies,
        turns,
        messages_sent,
    ):
        """The loop exits (max turns, or an empty agent reply) without the
        simulator ending the chat: the finalize step charges the call."""
        if agent_replies is not None:
            conversation.adapter.generate_response.side_effect = [
                {"content": reply, "usage": {}, "latency_ms": 80}
                for reply in agent_replies
            ]
        conversation.chat_service.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=[
                ChatMessage(role=ChatRole.USER, content="How can I help you today?")
            ],
            output_messages=[
                ChatMessage(
                    role=ChatRole.ASSISTANT, content="I have a question about my bill."
                )
            ],
            has_chat_ended=False,
        )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        assert conversation.adapter.generate_response.call_count == turns
        # One stored pair per message sent to the simulator, none chat-ended.
        stored = ChatMessageModel.objects.filter(call_execution=ongoing_call_execution)
        assert stored.count() == 2 * messages_sent
        ongoing_call_execution.refresh_from_db()
        # Set by the finalize step.
        assert ongoing_call_execution.status == CallExecution.CallStatus.ANALYZING
        conversation.legacy_charge.assert_called_once()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == _token_total(ongoing_call_execution)
        assert text_calls[0].properties["outcome"] == "completed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    @staticmethod
    def _agent_replies_then_stops():
        """One agent reply, then an empty one: the loop exits to the finalize
        step after one stored pair."""
        return [
            {"content": "How can I help you today?", "usage": {}, "latency_ms": 80},
            {"content": "", "usage": {}, "latency_ms": 80},
        ]

    def test_finalize_metrics_error_emits_one_event_for_the_tokens_used(
        self, conversation, stored_tokens, usage_events, ongoing_call_execution
    ):
        """The finalize step's metrics step raises before its charge: the call
        stays ANALYZING and is charged once, here, labelled store_error."""
        conversation.adapter.generate_response.side_effect = (
            self._agent_replies_then_stops()
        )
        conversation.chat_service.send_message.return_value = self._simulator_reply()

        with patch(
            "simulate.utils.chat_simulation._aggregate_chat_metrics",
            side_effect=RuntimeError("metrics failed"),
        ) as finalize_metrics:
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        finalize_metrics.assert_called_once()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ANALYZING
        conversation.legacy_charge.assert_not_called()
        tokens = _token_total(ongoing_call_execution)
        assert tokens == 2 * stored_tokens
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == tokens
        assert text_calls[0].properties["outcome"] == "store_error"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    def test_finalize_error_after_its_charge_emits_no_second_event(
        self, conversation, stored_tokens, usage_events, ongoing_call_execution
    ):
        """The finalize step charges the call, then its eval dispatch raises
        and the conversation marks the call FAILED: the charge was recorded in
        this attempt, so no partial charge follows despite the status."""
        conversation.adapter.generate_response.side_effect = (
            self._agent_replies_then_stops()
        )
        conversation.chat_service.send_message.return_value = self._simulator_reply()

        with patch(
            "simulate.services.test_executor._run_simulate_evaluations_task.apply_async",
            side_effect=RuntimeError("eval dispatch failed"),
        ) as eval_dispatch:
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        eval_dispatch.assert_called_once()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.FAILED
        conversation.legacy_charge.assert_called_once()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 2 * stored_tokens
        assert text_calls[0].properties["outcome"] == "completed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_initiate_chat_failure_after_its_first_message_emits_one_event(
        self,
        mock_initiate,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """initiate_chat stores the opening message, then raises: the outer
        handler charges the attempt once, as failed, for that message."""

        def store_then_fail(call_execution, *_):
            _store_message(call_execution, organization, workspace, tokens=7)
            raise Exception("Error initiating chat: notify failed")

        mock_initiate.side_effect = store_then_fail

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_called_once()
        mock_conversation.assert_not_called()
        mock_deduct_cost.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.FAILED
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 7
        assert text_calls[0].properties["total_tokens"] == 7
        assert text_calls[0].properties["outcome"] == "failed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.ChatServiceManager")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_real_initiate_chat_failure_is_charged_under_its_own_start(
        self,
        mock_check_balance,
        mock_chat_service_manager,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
    ):
        """The real initiate_chat writes its own started_at after the claim,
        stores the opening message, then raises: the attempt is charged once,
        as failed, under the id keyed on initiate_chat's start (the id a
        completed charge of the attempt would use), not the claim's."""
        claimed = {}
        updated = {}

        def balance_ok(*_, **__):
            # After the claim, before initiate_chat writes its own start.
            claimed["started_at"] = CallExecution.objects.get(
                id=ongoing_call_execution.id
            ).started_at
            return (True, 100.0, 10.0, None)

        def notify_after_the_opening_message(*_, **__):
            # The token estimator may not be installed: give the stored
            # opening message its tokens here, then fail.
            updated["rows"] = ChatMessageModel.objects.filter(
                call_execution=ongoing_call_execution
            ).update(tokens=7)
            raise RuntimeError("notify failed")

        mock_check_balance.side_effect = balance_ok
        chat_service = MagicMock()
        chat_service.provider.value = "langgraph"
        chat_service.create_assistant.return_value = CreateAssistantResult(
            success=True, assistant_id="asst-test-123"
        )
        chat_service.create_session.return_value = CreateSessionResult(
            success=True, session_id="session-test-123", messages=[]
        )
        mock_chat_service_manager.return_value = chat_service

        with (
            patch(
                "simulate.services.chat_sim.get_chat_initial_message",
                return_value=("Hi!", "default"),
            ),
            patch(
                "simulate.services.chat_sim.notify_simulation_update",
                side_effect=notify_after_the_opening_message,
            ),
        ):
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        chat_service.create_session.assert_called_once()
        assert updated == {"rows": 1}
        mock_conversation.assert_not_called()
        mock_deduct_cost.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.FAILED
        assert claimed["started_at"] is not None
        assert ongoing_call_execution.started_at != claimed["started_at"]
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 7
        assert text_calls[0].properties["outcome"] == "failed"
        # Keyed on the row's started_at as initiate_chat wrote it.
        _assert_attempt_event_id(text_calls, ongoing_call_execution)
        assert text_calls[0].event_id != text_call_usage_event_id(
            SimpleNamespace(
                id=ongoing_call_execution.id, started_at=claimed["started_at"]
            )
        )

    @pytest.mark.parametrize("session_opens", [True, False], ids=["opens", "fails"])
    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_real_initiate_never_restarts_a_call_cancelled_meanwhile(
        self,
        mock_check_balance,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        session_opens,
    ):
        """A user cancel lands while the real initiate_chat creates the chat
        session, which the provider then opens or fails to open: the call
        stays CANCELLED with its reason (never ONGOING again, never FAILED),
        no conversation runs, and nothing is charged or sent to evals."""
        cancelled_at = timezone.now()
        claimed = {}

        def cancel_while_creating_the_session(**_):
            # After this attempt's claim: the start it holds.
            claimed["started_at"] = CallExecution.objects.get(
                id=ongoing_call_execution.id
            ).started_at
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED,
                ended_reason="Cancelled by user",
                ended_at=cancelled_at,
            )
            if session_opens:
                return CreateSessionResult(
                    success=True, session_id="session-test-123", messages=[]
                )
            return CreateSessionResult(success=False, error="provider down")

        mock_check_balance.return_value = (True, 100.0, 10.0, None)
        chat_service = self._chat_service_for_real_initiate(
            cancel_while_creating_the_session
        )

        ran = self._run_with_real_initiate(ongoing_call_execution, chat_service)
        result, adapter, eval_dispatch, fail_unless_finished = ran

        assert result is False
        chat_service.create_assistant.assert_called_once()
        chat_service.create_session.assert_called_once()
        adapter.generate_response.assert_not_called()
        chat_service.send_message.assert_not_called()
        eval_dispatch.assert_not_called()
        mock_deduct_cost.assert_not_called()
        # Stopped by the claim-lost handler, not the generic failure path.
        fail_unless_finished.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.CANCELLED
        assert ongoing_call_execution.ended_reason == "Cancelled by user"
        assert ongoing_call_execution.ended_at == cancelled_at
        assert ongoing_call_execution.completed_at is None
        # No new start, session or opening message: the claim's start stays.
        assert claimed["started_at"] is not None
        assert ongoing_call_execution.started_at == claimed["started_at"]
        assert "chat_session_id" not in (ongoing_call_execution.call_metadata or {})
        assert not ChatMessageModel.objects.filter(
            call_execution=ongoing_call_execution
        ).exists()
        assert _text_call_events(usage_events) == []

    @pytest.mark.parametrize("session_opens", [True, False], ids=["opens", "fails"])
    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_real_initiate_never_restarts_a_call_failed_from_outside_meanwhile(
        self,
        mock_check_balance,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        session_opens,
    ):
        """The run's status endpoint (or a retry's usage-limit write) fails
        the call, leaving its start and completed_at, while the real
        initiate_chat creates the chat session: the call keeps that failure
        and its reason (never ONGOING again, never this attempt's FAILED), no
        conversation runs, and nothing is charged or sent to evals."""
        failed_at = timezone.now()
        claimed = {}

        def fail_while_creating_the_session(**_):
            claimed["started_at"] = CallExecution.objects.get(
                id=ongoing_call_execution.id
            ).started_at
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                status=CallExecution.CallStatus.FAILED,
                ended_reason="Closed by client",
                ended_at=failed_at,
            )
            if session_opens:
                return CreateSessionResult(
                    success=True, session_id="session-test-123", messages=[]
                )
            return CreateSessionResult(success=False, error="provider down")

        mock_check_balance.return_value = (True, 100.0, 10.0, None)
        chat_service = self._chat_service_for_real_initiate(
            fail_while_creating_the_session
        )

        ran = self._run_with_real_initiate(ongoing_call_execution, chat_service)
        result, adapter, eval_dispatch, fail_unless_finished = ran

        assert result is False
        chat_service.create_session.assert_called_once()
        adapter.generate_response.assert_not_called()
        chat_service.send_message.assert_not_called()
        eval_dispatch.assert_not_called()
        mock_deduct_cost.assert_not_called()
        fail_unless_finished.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.FAILED
        assert ongoing_call_execution.ended_reason == "Closed by client"
        assert ongoing_call_execution.ended_at == failed_at
        assert ongoing_call_execution.completed_at is None
        assert claimed["started_at"] is not None
        assert ongoing_call_execution.started_at == claimed["started_at"]
        assert "chat_session_id" not in (ongoing_call_execution.call_metadata or {})
        assert not ChatMessageModel.objects.filter(
            call_execution=ongoing_call_execution
        ).exists()
        assert _text_call_events(usage_events) == []

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_real_initiate_charges_nothing_for_a_call_another_attempt_took_over(
        self,
        mock_check_balance,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """A retry of the run claims the call (a new start, still ONGOING) and
        stores a message while this attempt's real initiate_chat creates its
        chat session: this attempt writes nothing, and charges nothing (the
        message is the retry's, charged under the retry's own id)."""
        claimed = {}

        def take_over_while_creating_the_session(**_):
            claimed["started_at"] = CallExecution.objects.get(
                id=ongoing_call_execution.id
            ).started_at
            claimed["retry_start"] = timezone.now()
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                started_at=claimed["retry_start"]
            )
            _store_message(ongoing_call_execution, organization, workspace, tokens=5)
            return CreateSessionResult(
                success=True, session_id="session-test-123", messages=[]
            )

        mock_check_balance.return_value = (True, 100.0, 10.0, None)
        chat_service = self._chat_service_for_real_initiate(
            take_over_while_creating_the_session
        )

        ran = self._run_with_real_initiate(ongoing_call_execution, chat_service)
        result, adapter, eval_dispatch, fail_unless_finished = ran

        assert result is False
        chat_service.create_session.assert_called_once()
        adapter.generate_response.assert_not_called()
        chat_service.send_message.assert_not_called()
        eval_dispatch.assert_not_called()
        mock_deduct_cost.assert_not_called()
        fail_unless_finished.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ONGOING
        assert claimed["started_at"] is not None
        assert ongoing_call_execution.started_at == claimed["retry_start"]
        assert ongoing_call_execution.assistant_id != "asst-test-123"
        assert "chat_session_id" not in (ongoing_call_execution.call_metadata or {})
        # Only the retry's message: no opening message of this attempt.
        stored = ChatMessageModel.objects.filter(call_execution=ongoing_call_execution)
        assert stored.count() == 1
        # Not under this attempt's claim, nor under any other id.
        assert _text_call_events(usage_events) == []

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.test_executor.TestExecutor._check_call_balance")
    def test_real_initiate_cancelled_after_its_start_charges_its_own_message(
        self,
        mock_check_balance,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
    ):
        """The real initiate_chat writes its own start and stores the opening
        message; a user cancel lands, then a later step of it fails: the call
        stays CANCELLED, and the attempt's own message is charged once, as
        stopped, under the id keyed on initiate_chat's start."""
        cancelled_at = timezone.now()
        claimed = {}
        updated = {}

        def balance_ok(*_, **__):
            # After the claim, before initiate_chat writes its own start.
            claimed["started_at"] = CallExecution.objects.get(
                id=ongoing_call_execution.id
            ).started_at
            return (True, 100.0, 10.0, None)

        def cancel_then_fail(*_, **__):
            # The token estimator may not be installed: give the stored
            # opening message its tokens here.
            updated["rows"] = ChatMessageModel.objects.filter(
                call_execution=ongoing_call_execution
            ).update(tokens=7)
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED,
                ended_reason="Cancelled by user",
                ended_at=cancelled_at,
            )
            raise RuntimeError("notify failed")

        def open_session(**_):
            return CreateSessionResult(
                success=True, session_id="session-test-123", messages=[]
            )

        mock_check_balance.side_effect = balance_ok
        chat_service = self._chat_service_for_real_initiate(open_session)

        ran = self._run_with_real_initiate(
            ongoing_call_execution, chat_service, notify=cancel_then_fail
        )
        result, adapter, eval_dispatch, fail_unless_finished = ran

        assert result is False
        assert updated == {"rows": 1}
        adapter.generate_response.assert_not_called()
        chat_service.send_message.assert_not_called()
        eval_dispatch.assert_not_called()
        mock_deduct_cost.assert_not_called()
        fail_unless_finished.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.CANCELLED
        assert ongoing_call_execution.ended_reason == "Cancelled by user"
        assert ongoing_call_execution.ended_at == cancelled_at
        assert claimed["started_at"] is not None
        assert ongoing_call_execution.started_at != claimed["started_at"]
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 7
        assert text_calls[0].properties["outcome"] == "stopped"
        # Keyed on the row's started_at as initiate_chat wrote it.
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    def _chat_service_for_real_initiate(self, create_session):
        """A chat service whose session create runs ``create_session``. Were
        the conversation to run, the simulator would end the chat at once,
        and the chat-ended store would charge it and dispatch evals."""
        chat_service = MagicMock()
        chat_service.provider.value = "langgraph"
        chat_service.create_assistant.return_value = CreateAssistantResult(
            success=True, assistant_id="asst-test-123"
        )
        chat_service.create_session.side_effect = create_session
        chat_service.get_session.return_value = GetSessionResult(
            success=True, session_id="session-test-123", messages=[]
        )
        chat_service.send_message.return_value = self._simulator_reply(chat_ended=True)
        return chat_service

    @staticmethod
    def _run_with_real_initiate(call_execution, chat_service, notify=None):
        """Run the prompt chat with the real initiate_chat and conversation,
        and only the provider, notifications and dispatches stubbed. Returns
        the result, the prompt adapter, the eval dispatch, and the generic
        failure write (a mock: any call to it means the run took the generic
        failure path)."""
        adapter = MagicMock()
        adapter.generate_response.return_value = {
            "content": "How can I help you today?",
            "usage": {},
            "latency_ms": 80,
        }
        with (
            patch(
                "simulate.services.chat_sim._get_chat_service",
                return_value=chat_service,
            ),
            patch(
                "simulate.services.prompt_based_agent_adapter.create_adapter_from_run_test",
                return_value=adapter,
            ),
            patch(
                "simulate.services.chat_sim.get_chat_initial_message",
                return_value=("Hi!", "default"),
            ),
            patch(
                "simulate.services.chat_sim.notify_simulation_update",
                side_effect=notify,
            ),
            patch("simulate.tasks.chat_sim.notify_simulation_update"),
            patch(
                "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
            ) as eval_dispatch,
            patch(
                "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
            ),
            patch(
                "simulate.services.chat_sim._fail_unless_finished"
            ) as fail_unless_finished,
        ):
            result = run_single_prompt_chat(str(call_execution.id))
        return result, adapter, eval_dispatch, fail_unless_finished

    def test_completed_prompt_chat_without_tokens_emits_no_event(
        self, conversation, usage_events, ongoing_call_execution
    ):
        """The simulator ends the chat but no stored message counts a token:
        the legacy charge runs, and no usage event is sent."""
        conversation.chat_service.send_message.return_value = self._simulator_reply(
            chat_ended=True
        )

        with patch(
            "simulate.tasks.chat_sim._calculate_tokens_from_messages", return_value=0
        ):
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.COMPLETED
        conversation.legacy_charge.assert_called_once()
        assert _token_total(ongoing_call_execution) == 0
        assert _text_call_events(usage_events) == []

    @pytest.mark.parametrize("ends", ["completed", "failed"])
    def test_rerun_is_charged_only_the_tokens_of_its_own_attempt(
        self,
        conversation,
        stored_tokens,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
        ends,
    ):
        """A rerun keeps the earlier attempt's messages and starts again from
        a fresh started_at (set when the call is registered again): its one
        charge, completed or partial, counts only its own messages."""
        registered_at = timezone.now()
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=1000,
            at=registered_at - timedelta(minutes=10),
        )
        # The earlier attempt's charge billed its 1000 tokens.
        _seed_billed_watermark(ongoing_call_execution, 1000)
        ongoing_call_execution.started_at = registered_at
        ongoing_call_execution.save(update_fields=["started_at"])
        if ends == "completed":
            conversation.chat_service.send_message.return_value = self._simulator_reply(
                chat_ended=True
            )
        else:
            first_reply = self._agent_replies_then_stops()[0]
            conversation.adapter.generate_response.side_effect = [
                first_reply,
                RuntimeError("agent error"),
            ]
            conversation.chat_service.send_message.return_value = (
                self._simulator_reply()
            )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is (ends == "completed")
        assert _token_total(ongoing_call_execution) == 1000 + 2 * stored_tokens
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 2 * stored_tokens
        assert text_calls[0].properties["total_tokens"] == 2 * stored_tokens
        assert text_calls[0].properties["outcome"] == ends
        _assert_attempt_event_id(text_calls, ongoing_call_execution, watermark=1000)

    def test_finalize_exit_rerun_is_charged_only_the_tokens_of_its_own_attempt(
        self,
        conversation,
        stored_tokens,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """The finalize exit (the loop ends on an empty agent reply) of a
        rerun: its charge counts only the messages stored since this
        attempt's start, not the earlier attempt's the rerun kept."""
        registered_at = timezone.now()
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=1000,
            at=registered_at - timedelta(minutes=10),
        )
        # The earlier attempt's charge billed its 1000 tokens.
        _seed_billed_watermark(ongoing_call_execution, 1000)
        ongoing_call_execution.started_at = registered_at
        ongoing_call_execution.save(update_fields=["started_at"])
        conversation.adapter.generate_response.side_effect = (
            self._agent_replies_then_stops()
        )
        conversation.chat_service.send_message.return_value = self._simulator_reply()

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        assert conversation.adapter.generate_response.call_count == 2
        ongoing_call_execution.refresh_from_db()
        # Set by the finalize step, which made the charge.
        assert ongoing_call_execution.status == CallExecution.CallStatus.ANALYZING
        conversation.legacy_charge.assert_called_once()
        assert _token_total(ongoing_call_execution) == 1000 + 2 * stored_tokens
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 2 * stored_tokens
        assert text_calls[0].properties["total_tokens"] == 2 * stored_tokens
        assert text_calls[0].properties["outcome"] == "completed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution, watermark=1000)

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_retry_blocked_by_usage_charges_the_interrupted_attempt_once(
        self,
        mock_initiate,
        mock_conversation,
        mock_close_connections,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """An earlier run stored messages and stopped without charging (its
        worker died), leaving the call ONGOING. The retry's usage check
        blocks: those tokens are still charged once, under the earlier
        attempt's event id."""
        earlier_start = timezone.now() - timedelta(minutes=10)
        ongoing_call_execution.started_at = earlier_start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=30,
            at=earlier_start + timedelta(seconds=1),
        )

        with patch(
            "ee.usage.services.metering.check_usage",
            return_value=MagicMock(allowed=False, reason="Usage limit exceeded"),
        ):
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_not_called()
        mock_conversation.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.FAILED
        assert ongoing_call_execution.started_at == earlier_start
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 30
        assert text_calls[0].properties["outcome"] == "failed"
        _assert_attempt_event_id(text_calls, ongoing_call_execution)

    def test_retry_charges_the_interrupted_attempt_and_itself_once_each(
        self,
        conversation,
        stored_tokens,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """The earlier run's unbilled tokens are charged from the watermark
        it left (0); the retry's own completed chat from the watermark that
        charge moved it to, without them."""
        earlier_start = timezone.now() - timedelta(minutes=10)
        ongoing_call_execution.started_at = earlier_start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=30,
            at=earlier_start + timedelta(seconds=1),
        )
        conversation.chat_service.send_message.return_value = self._simulator_reply(
            chat_ended=True
        )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is True
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 2
        earlier, retry = text_calls
        assert earlier.amount == 30
        assert earlier.properties["outcome"] == "failed"
        assert earlier.event_id == text_call_usage_event_id(
            ongoing_call_execution, watermark=0
        )
        assert retry.amount == 2 * stored_tokens
        assert retry.properties["outcome"] == "completed"
        assert retry.properties["watermark_from"] == 30
        _assert_attempt_event_id([retry], ongoing_call_execution, watermark=30)
        assert earlier.event_id != retry.event_id

    @pytest.mark.parametrize(
        "moved_to",
        [
            CallExecution.CallStatus.CANCELLED,
            CallExecution.CallStatus.FAILED,
            CallExecution.CallStatus.ANALYZING,
        ],
    )
    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_retry_of_a_call_moved_out_of_ongoing_charges_the_interrupted_attempt(
        self,
        mock_initiate,
        mock_conversation,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
        moved_to,
    ):
        """An earlier run stored messages and its worker died before it
        charged. Meanwhile a stop (CANCELLED), the chat timeout monitor
        (FAILED) or its own chat-ended store (ANALYZING) moved the call out of
        ONGOING. The retry starts nothing, yet charges those tokens once,
        under the earlier attempt's event id."""
        earlier_start = timezone.now() - timedelta(minutes=10)
        ongoing_call_execution.started_at = earlier_start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=30,
            at=earlier_start + timedelta(seconds=1),
        )
        CallExecution.objects.filter(id=ongoing_call_execution.id).update(
            status=moved_to
        )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        usage_allowed.assert_not_called()
        mock_initiate.assert_not_called()
        mock_conversation.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == moved_to
        assert ongoing_call_execution.started_at == earlier_start
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 30
        assert text_calls[0].properties["outcome"] == "failed"
        assert text_calls[0].event_id == text_call_usage_event_id(
            ongoing_call_execution, watermark=0
        )

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_retry_catch_up_counts_only_messages_stored_before_its_read(
        self,
        mock_initiate,
        mock_conversation,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """A message stored after the retry read the call (a still-live run
        wrote it) is billed once: the catch-up charge moves the billed-tokens
        watermark past it, so the live run's own charge sends nothing more."""
        from simulate.services.test_executor import TestExecutor

        earlier_start = timezone.now() - timedelta(minutes=10)
        ongoing_call_execution.started_at = earlier_start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=30,
            at=earlier_start + timedelta(seconds=1),
        )
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=500,
            at=timezone.now() + timedelta(minutes=10),
        )
        CallExecution.objects.filter(id=ongoing_call_execution.id).update(
            status=CallExecution.CallStatus.ANALYZING
        )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_not_called()
        mock_conversation.assert_not_called()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 530
        assert text_calls[0].event_id == text_call_usage_event_id(
            ongoing_call_execution, watermark=0
        )
        # The live run's charge of the same messages finds them billed.
        with patch("simulate.services.test_executor.deduct_cost_for_request"):
            TestExecutor._deduct_call_cost(
                CallExecution.objects.get(id=ongoing_call_execution.id),
                attempt_messages_only=True,
            )
        assert len(_text_call_events(usage_events)) == 1

    @pytest.mark.parametrize(
        "left_as",
        [CallExecution.CallStatus.ANALYZING, CallExecution.CallStatus.COMPLETED],
    )
    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_retry_after_the_attempt_charged_completed_reuses_its_event_id(
        self,
        mock_initiate,
        mock_conversation,
        mock_deduct_cost,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
        left_as,
    ):
        """The earlier run's chat-ended store or finalize step charged its
        completed chat, then the worker died before the activity returned.
        That charge moved the billed-tokens watermark, so the retry's
        catch-up finds nothing left to bill: one charge."""
        from simulate.services.test_executor import TestExecutor

        earlier_start = timezone.now() - timedelta(minutes=10)
        ongoing_call_execution.started_at = earlier_start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=30,
            at=earlier_start + timedelta(seconds=1),
        )
        ongoing_call_execution.status = left_as
        ongoing_call_execution.save(update_fields=["status"])
        # The earlier attempt's completed charge.
        TestExecutor._deduct_call_cost(
            ongoing_call_execution, attempt_messages_only=True
        )

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        usage_allowed.assert_not_called()
        mock_initiate.assert_not_called()
        mock_conversation.assert_not_called()
        mock_deduct_cost.assert_called_once()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == left_as
        assert ongoing_call_execution.started_at == earlier_start
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        [completed] = text_calls
        assert completed.properties["outcome"] == "completed"
        assert completed.event_id == text_call_usage_event_id(
            ongoing_call_execution, watermark=0
        )
        assert completed.amount == 30

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_a_run_that_loses_the_claim_starts_nothing_and_charges_nothing(
        self,
        mock_initiate,
        mock_conversation,
        mock_close_connections,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Another run of the activity starts the attempt between this run's
        read of the call and its claim: this run starts no second
        conversation and charges nothing."""
        other_start = timezone.now()

        def other_run_claims(*_):
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                started_at=other_start
            )
            _store_message(ongoing_call_execution, organization, workspace, tokens=30)
            return MagicMock(allowed=True)

        with patch(
            "ee.usage.services.metering.check_usage", side_effect=other_run_claims
        ):
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_not_called()
        mock_conversation.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ONGOING
        assert ongoing_call_execution.started_at == other_start
        assert _text_call_events(usage_events) == []

    @staticmethod
    def _another_runs_call(other_status):
        """The row as another run left it: started again (a new start), its
        chat ended (ANALYZING) or still running."""
        other_start = timezone.now() + timedelta(minutes=1)
        other_ended = other_status == CallExecution.CallStatus.ANALYZING
        return {
            "status": other_status,
            "started_at": other_start,
            "completed_at": other_start if other_ended else None,
            "ended_reason": "customer-ended-chat" if other_ended else None,
            "ended_at": None,
        }

    @pytest.mark.parametrize(
        "other_status",
        [CallExecution.CallStatus.ANALYZING, CallExecution.CallStatus.ONGOING],
    )
    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_a_run_failing_before_its_claim_never_fails_another_runs_call(
        self,
        mock_initiate,
        mock_conversation,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        other_status,
    ):
        """This run read the call, then fails before it claims it, while
        another run started the call again: that run's call is kept."""
        other_fields = self._another_runs_call(other_status)

        def other_run_moves_on_then_fail(*_):
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                **other_fields
            )
            raise RuntimeError("catch-up charge failed")

        with patch(
            "simulate.tasks.chat_sim._charge_interrupted_prompt_chat",
            side_effect=other_run_moves_on_then_fail,
        ):
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_not_called()
        mock_conversation.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        for name, value in other_fields.items():
            assert getattr(ongoing_call_execution, name) == value, name

    @pytest.mark.parametrize(
        "other_status",
        [CallExecution.CallStatus.ANALYZING, CallExecution.CallStatus.ONGOING],
    )
    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_a_run_failing_after_its_claim_never_fails_another_runs_call(
        self,
        mock_initiate,
        mock_conversation,
        mock_close_connections,
        usage_allowed,
        usage_events,
        ongoing_call_execution,
        other_status,
    ):
        """This run claims the call, then its initiate fails while another
        run started the call again: that run's call is kept."""
        other_fields = self._another_runs_call(other_status)

        def other_run_moves_on_then_fail(*_):
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                **other_fields
            )
            raise Exception("Error initiating chat: provider down")

        mock_initiate.side_effect = other_run_moves_on_then_fail

        result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_called_once()
        mock_conversation.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        for name, value in other_fields.items():
            assert getattr(ongoing_call_execution, name) == value, name

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.services.chat_sim.run_prompt_based_conversation")
    @patch("simulate.services.chat_sim.initiate_chat")
    def test_a_usage_refusal_never_fails_a_chat_that_ended_meanwhile(
        self,
        mock_initiate,
        mock_conversation,
        mock_close_connections,
        usage_events,
        ongoing_call_execution,
    ):
        """This run's usage check refuses while the live run it replaced
        ends its chat: the call stays ANALYZING, as that run left it."""
        ended_at = timezone.now()

        def chat_ends_then_refuse(*_):
            CallExecution.objects.filter(id=ongoing_call_execution.id).update(
                status=CallExecution.CallStatus.ANALYZING,
                completed_at=ended_at,
                ended_reason="customer-ended-chat",
            )
            return MagicMock(allowed=False, reason="Usage limit exceeded")

        with patch(
            "ee.usage.services.metering.check_usage",
            side_effect=chat_ends_then_refuse,
        ):
            result = run_single_prompt_chat(str(ongoing_call_execution.id))

        assert result is False
        mock_initiate.assert_not_called()
        mock_conversation.assert_not_called()
        ongoing_call_execution.refresh_from_db()
        assert ongoing_call_execution.status == CallExecution.CallStatus.ANALYZING
        assert ongoing_call_execution.completed_at == ended_at
        assert ongoing_call_execution.ended_reason == "customer-ended-chat"

    @patch(
        "simulate.services.test_executor.deduct_cost_for_request",
        side_effect=RuntimeError("legacy charge write failed"),
    )
    def test_a_failed_legacy_charge_still_emits_the_text_call_event(
        self,
        mock_deduct_cost,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        from simulate.services.test_executor import TestExecutor

        ongoing_call_execution.started_at = timezone.now()
        ongoing_call_execution.save(update_fields=["started_at"])
        ChatMessageModel.objects.create(
            call_execution=ongoing_call_execution,
            role=ChatMessageModel.RoleChoices.USER,
            messages=["Hello"],
            latency_ms=100,
            organization=organization,
            workspace=workspace,
            session_id="test-session-123",
            tokens=42,
        )

        TestExecutor._deduct_call_cost(ongoing_call_execution)

        mock_deduct_cost.assert_called_once()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 42
        assert text_calls[0].event_id == text_call_usage_event_id(
            ongoing_call_execution, watermark=0
        )


@pytest.mark.integration
@requires_ee_usage
class TestTextCallUsageEventId:
    """Each charge advances the call's billed-tokens watermark and is keyed on
    the watermark it started from: charging the same tokens again sends
    nothing, and a charge that repeats from the same watermark repeats its
    event_id, which the billing consumer de-duplicates on."""

    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    @patch("simulate.tasks.chat_sim._aggregate_chat_metrics")
    @patch("simulate.tasks.chat_sim._calculate_tokens_from_messages", return_value=9)
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_chat_ended_store_run_twice_reuses_the_event_id(
        self,
        mock_deduct_cost,
        mock_tokens,
        mock_aggregate,
        mock_eval_task,
        mock_monitor_task,
        mock_close_connections,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """The chat-ended store can run twice for one call (a dispatch that
        times out after it was queued falls back to a synchronous run)."""
        ongoing_call_execution.started_at = timezone.now()
        ongoing_call_execution.save(update_fields=["started_at"])

        for _ in range(2):
            result = store_chat_messages(
                call_execution_id=str(ongoing_call_execution.id),
                organization_id=str(organization.id),
                workspace_id=str(workspace.id),
                input_messages=[ChatMessage(role=ChatRole.USER, content="Bye")],
                output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")],
                chat_ended=True,
                chat_session_id="test-session-123",
                create_timestamp=timezone.now(),
            )
            assert result is True

        # The repeated store finds the chat ended: it stores and charges
        # nothing more.
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        uuid.UUID(text_calls[0].event_id)
        assert text_calls[0].event_id == text_call_usage_event_id(
            ongoing_call_execution, watermark=0
        )
        assert (
            ChatMessageModel.objects.filter(
                call_execution=ongoing_call_execution
            ).count()
            == 2
        )

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_deduct_call_cost_twice_reuses_the_event_id(
        self,
        mock_deduct_cost,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        from simulate.services.test_executor import TestExecutor

        ongoing_call_execution.started_at = timezone.now()
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(ongoing_call_execution, organization, workspace, tokens=42)

        # The finalize step passes its own object; the store reloads the row.
        TestExecutor._deduct_call_cost(
            ongoing_call_execution, attempt_messages_only=True
        )
        TestExecutor._deduct_call_cost(
            CallExecution.objects.get(id=ongoing_call_execution.id),
            attempt_messages_only=True,
        )

        # The second charge finds the 42 tokens already under the watermark.
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == 42
        assert text_calls[0].event_id == text_call_usage_event_id(
            ongoing_call_execution, watermark=0
        )

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_rerun_attempt_is_charged_only_its_own_messages(
        self,
        mock_deduct_cost,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """A rerun reuses the CallExecution row and keeps the earlier
        attempt's messages, but starts again: its charge has its own event id
        and bills only the tokens above the earlier charge's watermark."""
        from simulate.services.test_executor import TestExecutor

        first_start = timezone.now() - timedelta(hours=1)
        ongoing_call_execution.started_at = first_start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=1000,
            at=first_start + timedelta(seconds=1),
        )
        TestExecutor._deduct_call_cost(
            ongoing_call_execution, attempt_messages_only=True
        )

        second_start = first_start + timedelta(minutes=5)
        ongoing_call_execution.started_at = second_start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=42,
            at=second_start + timedelta(seconds=1),
        )
        TestExecutor._deduct_call_cost(
            ongoing_call_execution, attempt_messages_only=True
        )

        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 2
        assert text_calls[0].event_id != text_calls[1].event_id
        assert [event.amount for event in text_calls] == [1000, 42]
        assert text_calls[1].properties["total_tokens"] == 42
        assert text_calls[1].properties["watermark_from"] == 1000
        assert text_calls[1].properties["cumulative_tokens"] == 1042

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_without_attempt_scope_every_stored_message_is_charged(
        self,
        mock_deduct_cost,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Callers that do not ask for this attempt's messages only (ingested
        chats) are charged as before: every stored message of the call."""
        from simulate.services.test_executor import TestExecutor

        start = timezone.now()
        ongoing_call_execution.started_at = start
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(
            ongoing_call_execution,
            organization,
            workspace,
            tokens=1000,
            at=start - timedelta(minutes=5),
        )
        _store_message(ongoing_call_execution, organization, workspace, tokens=42)

        TestExecutor._deduct_call_cost(ongoing_call_execution)

        text_calls = _text_call_events(usage_events)
        assert [event.amount for event in text_calls] == [1042]

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_completed_chat_without_tokens_emits_no_text_call_event(
        self,
        mock_deduct_cost,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """No tokens, no event, as for a partial charge; the legacy charge
        still runs."""
        from simulate.services.test_executor import TestExecutor

        ongoing_call_execution.started_at = timezone.now()
        ongoing_call_execution.save(update_fields=["started_at"])
        _store_message(ongoing_call_execution, organization, workspace, tokens=0)

        TestExecutor._deduct_call_cost(
            ongoing_call_execution, attempt_messages_only=True
        )

        mock_deduct_cost.assert_called_once()
        assert _text_call_events(usage_events) == []

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_unstarted_call_reuses_its_fallback_event_id(
        self,
        mock_deduct_cost,
        usage_events,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        """Without started_at the id is still keyed on the call and its
        watermark, and a repeated charge sends nothing more."""
        from simulate.services.test_executor import TestExecutor

        assert ongoing_call_execution.started_at is None
        fallback_id = text_call_usage_event_id(ongoing_call_execution, watermark=0)
        uuid.UUID(fallback_id)
        _store_message(ongoing_call_execution, organization, workspace, tokens=42)

        TestExecutor._deduct_call_cost(ongoing_call_execution)
        TestExecutor._deduct_call_cost(
            CallExecution.objects.get(id=ongoing_call_execution.id)
        )

        text_calls = _text_call_events(usage_events)
        assert [event.event_id for event in text_calls] == [fallback_id]
        assert text_calls[0].amount == 42


requires_cloud_billing = pytest.mark.skipif(
    not has_ee("ee.cloud"), reason="requires ee/cloud billing.yaml and its consumer"
)


def _drain():
    from ee.cloud.billing.consumer import process_batch

    while process_batch():
        pass


@pytest.mark.integration
@pytest.mark.requires_ee
@requires_ee_usage
@requires_cloud_billing
class TestTextCallChargedOnceByTheConsumer:
    """Through the real usage stream and billing consumer: charging one chat
    attempt again adds no ledger row and no usage."""

    @pytest.fixture
    def ledger(self, settings, organization):
        """The real usage stream, emptied before and after, and the consumer's
        group; the organization on the free plan."""
        from ee.usage.models.usage import (
            OrganizationSubscription,
            PlanChoices,
            SubscriptionTier,
        )
        from ee.usage.services.emitter import get_redis

        tier, _ = SubscriptionTier.objects.get_or_create(
            name="free", defaults={"wallet_refill_amount": 0}
        )
        if not OrganizationSubscription.objects.filter(
            organization=organization
        ).exists():
            OrganizationSubscription.objects.create(
                organization=organization,
                subscription_tier=tier,
                plan=PlanChoices.FREE.value,
            )

        redis = get_redis()
        # ee.cloud is absent in the open-source tree, so it is imported on its own.
        from ee.cloud.billing.consumer import _ensure_consumer_group

        def purge():
            for pattern in ("usage:*", "plan:*", "pause:*", "budget:*"):
                for key in redis.keys(pattern):
                    redis.delete(key)

        purge()
        _ensure_consumer_group()
        settings.USAGE_EVENTS_ENABLED = True
        yield
        purge()

    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_a_repeated_charge_of_one_attempt_is_one_ledger_row(
        self,
        mock_deduct_cost,
        ledger,
        ongoing_call_execution,
        organization,
        workspace,
    ):
        from ee.usage.models.usage import UsageEventLog, UsageSummary
        from simulate.services.test_executor import TestExecutor

        def usage():
            return {
                (summary.dimension, summary.period): summary.total_usage
                for summary in UsageSummary.objects.filter(organization=organization)
            }

        ongoing_call_execution.started_at = timezone.now()
        ongoing_call_execution.save(update_fields=["started_at"])
        ChatMessageModel.objects.create(
            call_execution=ongoing_call_execution,
            role=ChatMessageModel.RoleChoices.USER,
            messages=["Hello"],
            latency_ms=100,
            organization=organization,
            workspace=workspace,
            session_id="test-session-123",
            tokens=42,
        )

        TestExecutor._deduct_call_cost(ongoing_call_execution)
        _drain()

        row = UsageEventLog.objects.get(organization=organization)
        assert row.event_type == "text_call"
        assert row.event_id == uuid.UUID(
            text_call_usage_event_id(ongoing_call_execution, watermark=0)
        )
        charged = usage()
        # Not vacuous: the first charge reached the summary.
        assert charged

        # The same attempt charged again (the store run twice, or the store
        # and the finalize step), from a reloaded row as the store does.
        TestExecutor._deduct_call_cost(
            CallExecution.objects.get(id=ongoing_call_execution.id)
        )
        _drain()

        assert UsageEventLog.objects.filter(organization=organization).count() == 1
        assert usage() == charged


# ============================================================================
# API-level tests: empty-persona-response gate through send_message_to_chat
# (the orchestration the ChatSendMessageView calls) with the real
# FutureAGIChatService engine and a mocked simulator LLM.
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestSendMessageToChatEmptyGate:
    """When the simulator persona returns an empty message twice, the send must
    surface as a failed call execution rather than delivering "" to the agent.
    """

    @pytest.fixture
    def wired_call_execution(self, ongoing_call_execution, organization, workspace):
        """An ongoing chat call wired to a real FutureAGI chat session."""
        from simulate.models.chat_simulator import (
            ChatSimulatorAssistant,
            ChatSimulatorSession,
        )

        assistant = ChatSimulatorAssistant.objects.create(
            name="Persona",
            system_prompt="You are a customer contacting support.",
            model="gpt-4o",
            temperature=0.9,
            max_tokens=800,
            organization=organization,
            workspace=workspace,
        )
        session = ChatSimulatorSession.objects.create(
            assistant=assistant,
            messages=[{"role": "user", "content": "Hi, I need help."}],
            call_execution=ongoing_call_execution,
            organization=organization,
            workspace=workspace,
        )
        ongoing_call_execution.call_metadata["chat_session_id"] = str(session.id)
        ongoing_call_execution.save(update_fields=["call_metadata"])
        return ongoing_call_execution

    def test_empty_twice_marks_call_execution_failed(
        self, wired_call_execution, organization, workspace
    ):
        from simulate.services.futureagi_chat.service import FutureAGIChatService

        empty = {
            "content": "  ",
            "has_chat_ended": False,
            "ended_reason": None,
            "usage": LLMUsage(),
        }

        with patch.object(
            FutureAGIChatService, "_call_llm", side_effect=[empty, empty]
        ):
            with pytest.raises(Exception) as exc_info:
                send_message_to_chat(
                    wired_call_execution,
                    organization,
                    workspace,
                    [ChatMessage(role=ChatRole.USER, content="Let me look that up.")],
                    store_sync=True,
                )

        assert "Simulator returned an empty message twice" in str(exc_info.value)

        wired_call_execution.refresh_from_db()
        assert wired_call_execution.status == CallExecution.CallStatus.FAILED
        assert (
            "Simulator returned an empty message twice"
            in wired_call_execution.ended_reason
        )

    @patch("simulate.tasks.chat_sim.store_chat_messages.apply_async")
    def test_empty_then_nonempty_recovers(
        self, mock_store_task, wired_call_execution, organization, workspace
    ):
        from simulate.services.futureagi_chat.service import FutureAGIChatService

        responses = [
            {
                "content": "",
                "has_chat_ended": False,
                "ended_reason": None,
                "usage": LLMUsage(),
            },
            {
                "content": "Okay, my id is CI-789.",
                "has_chat_ended": False,
                "ended_reason": None,
                "usage": LLMUsage(input_tokens=4, output_tokens=6, total_tokens=10),
            },
        ]

        with patch.object(FutureAGIChatService, "_call_llm", side_effect=responses):
            result = send_message_to_chat(
                wired_call_execution,
                organization,
                workspace,
                [ChatMessage(role=ChatRole.USER, content="Let me look that up.")],
            )

        assert result["chat_ended"] is False
        assert result["output_message"][0].content == "Okay, my id is CI-789."
        mock_store_task.assert_called_once()

        wired_call_execution.refresh_from_db()
        assert wired_call_execution.status == CallExecution.CallStatus.ONGOING


# ============================================================================
# ChatSendMessageView: initiate_chat=true only starts a chat once
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestChatSendMessageViewInitiateOnce:
    """A second initiate_chat=true on a started chat is refused (409) before
    any write: it would move started_at past the turns already stored, and
    the chat-ended charge counts only messages stored since started_at."""

    TURN_TOKENS = 10
    TURNS = 3

    @pytest.fixture
    def chat_service(self):
        """The simulator's chat service and the balance check, stood in. Kept
        active for every POST, so an unguarded re-initiate would succeed."""
        service = MagicMock()
        service.provider.value = "langgraph"
        service.create_assistant.return_value = CreateAssistantResult(
            success=True, assistant_id="asst-view-123"
        )
        service.create_session.return_value = CreateSessionResult(
            success=True, session_id="session-view-123", messages=[]
        )
        with (
            patch(
                "simulate.services.chat_sim.ChatServiceManager", return_value=service
            ),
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
            yield service

    @staticmethod
    def _initiate(auth_client, call_execution):
        return auth_client.post(
            f"/simulate/call-executions/{call_execution.id}/chat/send-message/",
            {"initiate_chat": True},
            format="json",
        )

    def _start_and_store_turns(
        self, auth_client, chat_service, call_execution, organization, workspace
    ):
        response = self._initiate(auth_client, call_execution)
        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        for _ in range(self.TURNS):
            _store_message(
                call_execution, organization, workspace, tokens=self.TURN_TOKENS
            )
        return call_execution.started_at

    def test_first_initiate_starts_the_chat(
        self, auth_client, chat_service, call_execution
    ):
        assert call_execution.started_at is None

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.started_at is not None
        assert call_execution.call_metadata["chat_session_id"] == "session-view-123"
        assert (
            ChatMessageModel.objects.filter(call_execution=call_execution).count() == 1
        )
        chat_service.create_assistant.assert_called_once()
        chat_service.create_session.assert_called_once()

    def test_reinitiate_of_a_started_chat_is_refused_before_any_write(
        self, auth_client, chat_service, call_execution, organization, workspace
    ):
        from simulate.services.test_executor import text_call_usage_totals

        started_at = self._start_and_store_turns(
            auth_client, chat_service, call_execution, organization, workspace
        )
        stored = ChatMessageModel.objects.filter(call_execution=call_execution).count()
        assert stored == 1 + self.TURNS

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        assert "This chat has already started." in str(response.content)
        call_execution.refresh_from_db()
        assert call_execution.started_at == started_at
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.call_metadata["chat_session_id"] == "session-view-123"
        assert (
            ChatMessageModel.objects.filter(call_execution=call_execution).count()
            == stored
        )
        chat_service.create_assistant.assert_called_once()
        chat_service.create_session.assert_called_once()
        # The attempt's charge still covers every turn stored before the POST.
        turns, total_tokens = text_call_usage_totals(call_execution, since_start=True)
        assert turns == stored
        assert total_tokens == _token_total(call_execution)
        assert total_tokens >= self.TURNS * self.TURN_TOKENS

    def test_reinitiate_of_a_completed_chat_is_refused(
        self, auth_client, chat_service, call_execution
    ):
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save(update_fields=["status"])

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED
        assert call_execution.started_at is None
        chat_service.create_assistant.assert_not_called()
        assert not ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).exists()

    def test_initiate_of_a_prompt_run_call_is_refused_before_any_write(
        self, auth_client, chat_service, run_test, call_execution
    ):
        # A rerun leaves a running prompt call PENDING with no started_at
        # while its attempt still runs; only that attempt starts the chat.
        run_test.source_type = RunTest.SourceTypes.PROMPT
        run_test.save(update_fields=["source_type"])
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert call_execution.started_at is None

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert call_execution.started_at is None
        assert "chat_session_id" not in call_execution.call_metadata
        chat_service.create_assistant.assert_not_called()
        assert not ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).exists()

    def test_a_first_initiate_that_lost_the_race_is_refused(
        self, auth_client, chat_service, call_execution, organization, workspace
    ):
        # The row as a second first-initiate read it, before the first
        # initiate started the chat.
        stale = CallExecution.objects.get(id=call_execution.id)
        started_at = self._start_and_store_turns(
            auth_client, chat_service, call_execution, organization, workspace
        )
        stored = ChatMessageModel.objects.filter(call_execution=call_execution).count()

        with patch(
            "simulate.views.chat_simulation.get_object_or_404", return_value=stale
        ):
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.started_at == started_at
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.call_metadata["chat_session_id"] == "session-view-123"
        assert (
            ChatMessageModel.objects.filter(call_execution=call_execution).count()
            == stored
        )
        chat_service.create_assistant.assert_called_once()
        chat_service.create_session.assert_called_once()

    def test_a_failed_first_initiate_releases_its_claim(
        self, auth_client, chat_service, call_execution
    ):
        chat_service.create_assistant.return_value = CreateAssistantResult(
            success=False, error="Service unavailable"
        )

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 500, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.started_at is None
        assert not ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).exists()

        # Nothing was started, so the call can be initiated again.
        chat_service.create_assistant.return_value = CreateAssistantResult(
            success=True, assistant_id="asst-view-123"
        )
        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.started_at is not None

    def test_an_initiate_in_progress_is_refused(
        self, auth_client, chat_service, call_execution
    ):
        # Another initiate holds the claim: PENDING, with a start just written.
        claimed_at = timezone.now()
        CallExecution.objects.filter(id=call_execution.id).update(started_at=claimed_at)

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert call_execution.started_at == claimed_at
        chat_service.create_assistant.assert_not_called()

    def test_a_first_initiate_that_read_the_row_before_a_claim_is_refused(
        self, auth_client, chat_service, call_execution
    ):
        # Read before the other initiate claimed the call; the claim leaves
        # the status PENDING, so only the start in the claim tells them apart.
        stale = CallExecution.objects.get(id=call_execution.id)
        claimed_at = timezone.now()
        CallExecution.objects.filter(id=call_execution.id).update(started_at=claimed_at)

        with patch(
            "simulate.views.chat_simulation.get_object_or_404", return_value=stale
        ):
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert call_execution.started_at == claimed_at
        chat_service.create_assistant.assert_not_called()

    def test_an_abandoned_claim_can_be_initiated_again(
        self, auth_client, chat_service, call_execution
    ):
        # The initiate that claimed the call died before storing a message.
        from simulate.views.chat_simulation import CHAT_START_CLAIM_TIMEOUT

        abandoned_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=call_execution.id).update(
            started_at=abandoned_at
        )

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.started_at > abandoned_at
        assert (
            ChatMessageModel.objects.filter(call_execution=call_execution).count() == 1
        )

    def test_a_failure_after_the_first_message_keeps_the_start(
        self, auth_client, chat_service, call_execution
    ):
        # The first message is stored, then initiate_chat fails: the message
        # counts from this start, so the start stays and is not initiated again.
        with patch(
            "simulate.services.chat_sim.notify_simulation_update",
            side_effect=RuntimeError("notify failed"),
        ):
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 500, response.content
        call_execution.refresh_from_db()
        started_at = call_execution.started_at
        assert started_at is not None
        assert (
            ChatMessageModel.objects.filter(call_execution=call_execution).count() == 1
        )

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.started_at == started_at
        chat_service.create_assistant.assert_called_once()

    def test_a_reclaim_refuses_once_a_message_is_stored_after_the_read(
        self, auth_client, chat_service, call_execution, organization, workspace
    ):
        # The gate read an abandoned claim, then a message under that start was
        # stored before the reclaim's UPDATE: the UPDATE matches no row.
        from simulate.views.chat_simulation import CHAT_START_CLAIM_TIMEOUT

        started_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=call_execution.id).update(started_at=started_at)
        _store_message(call_execution, organization, workspace, tokens=self.TURN_TOKENS)

        with patch(
            "simulate.views.chat_simulation._has_messages_since", return_value=False
        ):
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.started_at == started_at
        chat_service.create_assistant.assert_not_called()

    def test_an_initiate_whose_claim_was_taken_over_writes_no_start(
        self, auth_client, chat_service, call_execution
    ):
        # A slow first initiate: while it builds the chat, another initiate
        # takes over the claim. The first one's fenced start write lands nowhere.
        taken_over_at = timezone.now() + timedelta(seconds=1)

        def taken_over_meanwhile(*args, **kwargs):
            CallExecution.objects.filter(id=call_execution.id).update(
                started_at=taken_over_at
            )
            return CreateAssistantResult(success=True, assistant_id="asst-view-123")

        chat_service.create_assistant.side_effect = taken_over_meanwhile

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.started_at == taken_over_at
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert "chat_session_id" not in call_execution.call_metadata
        assert not ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).exists()

    def test_a_failed_initiate_leaves_a_start_another_initiate_wrote(
        self, auth_client, chat_service, call_execution
    ):
        # The first initiate fails after another initiate wrote its own start:
        # neither its fenced failure write nor its release touches that start.
        other_start = timezone.now() + timedelta(seconds=1)

        def taken_over_then_failed(*args, **kwargs):
            CallExecution.objects.filter(id=call_execution.id).update(
                started_at=other_start
            )
            return CreateAssistantResult(success=False, error="Service unavailable")

        chat_service.create_assistant.side_effect = taken_over_then_failed

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.started_at == other_start
        assert call_execution.status == CallExecution.CallStatus.PENDING

    def test_an_old_start_with_messages_since_is_not_claimed_again(
        self, auth_client, chat_service, call_execution, organization, workspace
    ):
        # A failed chat that stored turns: its start counts them for the
        # charge, so it is not moved.
        from simulate.views.chat_simulation import CHAT_START_CLAIM_TIMEOUT

        started_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=call_execution.id).update(
            started_at=started_at, status=CallExecution.CallStatus.FAILED
        )
        _store_message(call_execution, organization, workspace, tokens=self.TURN_TOKENS)

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.started_at == started_at
        assert call_execution.status == CallExecution.CallStatus.FAILED
        chat_service.create_assistant.assert_not_called()

    def test_a_failure_after_initiate_wrote_its_own_start_releases_it(
        self, auth_client, chat_service, call_execution
    ):
        # The first message insert fails after initiate_chat wrote its start.
        with patch("simulate.services.chat_sim.ChatMessageModel") as messages:
            messages.objects.create.side_effect = RuntimeError("insert failed")
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 500, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.started_at is None

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.started_at is not None

    def test_an_initiate_stopped_by_a_non_exception_releases_its_claim(
        self, auth_client, chat_service, call_execution
    ):
        class Stopped(BaseException):
            pass

        with (
            patch(
                "simulate.views.chat_simulation.initiate_chat",
                side_effect=Stopped(),
            ),
            pytest.raises(Stopped),
        ):
            self._initiate(auth_client, call_execution)

        call_execution.refresh_from_db()
        assert call_execution.started_at is None
        # A first start's claim is released as it was read: still PENDING.
        assert call_execution.status == CallExecution.CallStatus.PENDING

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING

    @staticmethod
    def _fail_start(call_execution):
        """The call as a failed start leaves it once its claim is released:
        FAILED with its reason and end time, no start. It may be retried."""
        failed_at = timezone.now() - timedelta(minutes=1)
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.FAILED,
            started_at=None,
            completed_at=None,
            ended_reason="provider down",
            ended_at=failed_at,
        )
        call_execution.refresh_from_db()
        return failed_at

    def test_a_retry_never_revives_a_call_the_client_failed_meanwhile(
        self, auth_client, chat_service, call_execution
    ):
        failed_at = self._fail_start(call_execution)
        during_claim = []

        def failed_by_the_client(**kwargs):
            # The client's status PATCH lands while the session is created,
            # written as CallExecutionStatusUpdateView writes it: FAILED with
            # its generic reason, the earlier end time kept. Recorded, not
            # asserted here: initiate_chat would turn an assert into a failure.
            row = CallExecution.objects.get(id=call_execution.id)
            during_claim.append(row.status)
            row.status = CallExecution.CallStatus.FAILED
            row.ended_reason = "Error processing simulation"
            row.save(update_fields=["status", "ended_at", "ended_reason"])
            return CreateSessionResult(
                success=True, session_id="session-view-123", messages=[]
            )

        chat_service.create_session.side_effect = failed_by_the_client

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        assert during_claim == [CallExecution.CallStatus.PENDING]
        chat_service.create_session.assert_called_once()
        call_execution.refresh_from_db()
        # The client's FAILED stands: the start was not written over it.
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.ended_reason == "Error processing simulation"
        assert call_execution.ended_at == failed_at
        assert call_execution.started_at is None
        assert call_execution.assistant_id is None
        assert "chat_session_id" not in (call_execution.call_metadata or {})
        assert not ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).exists()

    def test_a_released_retry_claim_restores_the_failed_start(
        self, auth_client, chat_service, call_execution
    ):
        from simulate.views.chat_simulation import _is_retryable_failed_start

        self._fail_start(call_execution)
        during_claim = []

        def claim_seen_then_stopped(**kwargs):
            # initiate_chat stops before any write of its own.
            row = CallExecution.objects.get(id=kwargs["call_execution"].id)
            during_claim.append(
                (row.status, row.started_at, kwargs["call_execution"].status)
            )
            during_claim.append(kwargs["claimed_at"])
            raise RuntimeError("provider down again")

        with patch(
            "simulate.views.chat_simulation.initiate_chat",
            side_effect=claim_seen_then_stopped,
        ):
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 500, response.content
        [(row_status, row_start, entry_status), claimed_at] = during_claim
        # While claimed, the retried start is PENDING on the claim.
        assert row_status == CallExecution.CallStatus.PENDING
        assert entry_status == CallExecution.CallStatus.PENDING
        assert row_start == claimed_at
        call_execution.refresh_from_db()
        # Released: the failed start as it was, so it may be retried again.
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.started_at is None
        assert call_execution.completed_at is None
        assert call_execution.ended_reason == "provider down"
        assert _is_retryable_failed_start(call_execution)

    def test_a_cancel_during_a_retry_claim_is_not_restored_to_failed(
        self, auth_client, chat_service, call_execution
    ):
        self._fail_start(call_execution)

        def cancelled_meanwhile(**kwargs):
            # A user cancel of the run lands while the session is created.
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.CANCELLED,
                ended_reason="Cancelled by user",
            )
            return CreateSessionResult(
                success=True, session_id="session-view-123", messages=[]
            )

        chat_service.create_session.side_effect = cancelled_meanwhile

        response = self._initiate(auth_client, call_execution)

        assert response.status_code == 409, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.CANCELLED
        assert call_execution.ended_reason == "Cancelled by user"
        assert call_execution.started_at is None
        assert "chat_session_id" not in (call_execution.call_metadata or {})

    @pytest.mark.parametrize("retry_claim", [True, False])
    def test_a_takeover_of_a_stranded_retry_claim_restores_the_failed_start(
        self, auth_client, chat_service, call_execution, retry_claim
    ):
        # A retry's claim was left PENDING (its process died before its
        # release). The takeover's release puts the failed start back. A plain
        # first-start claim (no failure end kept) is released as PENDING.
        from simulate.views.chat_simulation import (
            CHAT_START_CLAIM_TIMEOUT,
            _is_retryable_failed_start,
        )

        failed_at = self._fail_start(call_execution)
        stranded_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.PENDING,
            started_at=stranded_at,
            ended_at=failed_at if retry_claim else None,
        )

        with patch(
            "simulate.views.chat_simulation.initiate_chat",
            side_effect=RuntimeError("provider down again"),
        ) as initiate:
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 500, response.content
        initiate.assert_called_once()
        call_execution.refresh_from_db()
        assert call_execution.started_at is None
        assert call_execution.ended_reason == "provider down"
        if retry_claim:
            assert call_execution.status == CallExecution.CallStatus.FAILED
            assert call_execution.ended_at == failed_at
            assert _is_retryable_failed_start(call_execution)
        else:
            assert call_execution.status == CallExecution.CallStatus.PENDING

    def test_a_retry_claims_a_stranded_claim_the_sweep_restored_after_its_read(
        self, auth_client, chat_service, call_execution
    ):
        # The retry read the stranded claim; the chat timeout sweep then put
        # the failed start back before the retry's claim UPDATE.
        from simulate.views.chat_simulation import CHAT_START_CLAIM_TIMEOUT

        self._fail_start(call_execution)
        stranded_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.PENDING, started_at=stranded_at
        )
        stale = CallExecution.objects.get(id=call_execution.id)
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.FAILED, started_at=None
        )

        with patch(
            "simulate.views.chat_simulation.get_object_or_404", return_value=stale
        ):
            response = self._initiate(auth_client, call_execution)

        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert call_execution.started_at > stranded_at

    def _read_stranded_retry_claim(self, call_execution):
        """The retry's read of a stranded retry claim: PENDING on a start older
        than the claim timeout, the failure's end kept. Returns the read and
        the failure's end time."""
        from simulate.views.chat_simulation import CHAT_START_CLAIM_TIMEOUT

        failed_at = self._fail_start(call_execution)
        stranded_at = timezone.now() - CHAT_START_CLAIM_TIMEOUT - timedelta(minutes=1)
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.PENDING, started_at=stranded_at
        )
        return CallExecution.objects.get(id=call_execution.id), failed_at

    def _initiate_after_read(self, auth_client, call_execution, stale):
        """Initiate on `stale`, the call as the view read it."""
        with patch(
            "simulate.views.chat_simulation.get_object_or_404", return_value=stale
        ):
            return self._initiate(auth_client, call_execution)

    @pytest.mark.parametrize("restored_first", [True, False])
    def test_a_retry_does_not_claim_a_stranded_claim_the_abandoned_pass_closed(
        self, auth_client, chat_service, call_execution, restored_first
    ):
        # The retry read the stranded claim; the abandoned pass then closed
        # the call (after the restore put the failed start back, or before).
        stale, _ = self._read_stranded_retry_claim(call_execution)
        closed_at = timezone.now()
        closed = {
            "status": CallExecution.CallStatus.FAILED,
            "completed_at": closed_at,
            "ended_reason": "Chat abandoned",
        }
        if restored_first:
            closed["started_at"] = None
        CallExecution.objects.filter(id=call_execution.id).update(**closed)
        call_execution.refresh_from_db()
        before = call_execution.started_at

        response = self._initiate_after_read(auth_client, call_execution, stale)

        assert response.status_code == 409, response.content
        chat_service.create_session.assert_not_called()
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.started_at == before
        assert call_execution.completed_at == closed_at
        assert call_execution.ended_reason == "Chat abandoned"

    @pytest.mark.parametrize(
        "taken_status",
        [CallExecution.CallStatus.PENDING, CallExecution.CallStatus.ONGOING],
    )
    def test_a_retry_does_not_claim_a_stranded_claim_another_initiate_took(
        self, auth_client, chat_service, call_execution, taken_status
    ):
        # The retry read the stranded claim; the sweep put the failed start
        # back and another initiate then claimed it (PENDING on its claim)
        # or started the chat (ONGOING).
        stale, failed_at = self._read_stranded_retry_claim(call_execution)
        taken_at = timezone.now()
        CallExecution.objects.filter(id=call_execution.id).update(
            status=taken_status, started_at=taken_at
        )

        response = self._initiate_after_read(auth_client, call_execution, stale)

        assert response.status_code == 409, response.content
        chat_service.create_session.assert_not_called()
        call_execution.refresh_from_db()
        assert call_execution.status == taken_status
        assert call_execution.started_at == taken_at
        assert call_execution.completed_at is None
        assert call_execution.ended_at == failed_at

    def test_a_failed_initiate_on_a_restored_stranded_claim_restores_it(
        self, auth_client, chat_service, call_execution
    ):
        # The retry claims the failed start the sweep put back after its read
        # (the second claim); initiate_chat then fails before any write of its
        # own. The release puts the failed start back, as for the first claim.
        from simulate.views.chat_simulation import _is_retryable_failed_start

        stale, failed_at = self._read_stranded_retry_claim(call_execution)
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.FAILED, started_at=None
        )
        during_claim = []

        def claim_seen_then_stopped(**kwargs):
            row = CallExecution.objects.get(id=kwargs["call_execution"].id)
            during_claim.append((row.status, row.started_at, kwargs["claimed_at"]))
            raise RuntimeError("provider down again")

        with patch(
            "simulate.views.chat_simulation.initiate_chat",
            side_effect=claim_seen_then_stopped,
        ):
            response = self._initiate_after_read(auth_client, call_execution, stale)

        assert response.status_code == 500, response.content
        [(row_status, row_start, claimed_at)] = during_claim
        assert row_status == CallExecution.CallStatus.PENDING
        assert row_start == claimed_at
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.started_at is None
        assert call_execution.completed_at is None
        assert call_execution.ended_reason == "provider down"
        assert call_execution.ended_at == failed_at
        assert _is_retryable_failed_start(call_execution)

    def test_a_retry_does_not_claim_a_restored_claim_whose_run_failed_since(
        self, auth_client, chat_service, call_execution
    ):
        # The retry read the stranded claim and its open run; the sweep put
        # the failed start back and the run's roll-up then failed the run (its
        # last open call). The run check passed on the earlier read.
        stale, failed_at = self._read_stranded_retry_claim(call_execution)
        assert stale.test_execution.status == TestExecution.ExecutionStatus.PENDING
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.FAILED, started_at=None
        )
        TestExecution.objects.filter(id=stale.test_execution_id).update(
            status=TestExecution.ExecutionStatus.FAILED
        )

        response = self._initiate_after_read(auth_client, call_execution, stale)

        assert response.status_code == 409, response.content
        chat_service.create_session.assert_not_called()
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.started_at is None
        assert call_execution.completed_at is None
        assert call_execution.ended_at == failed_at

    def test_a_send_during_a_retry_claim_is_refused_without_a_write(
        self, auth_client, chat_service, call_execution
    ):
        # While a retry's claim holds the failed start PENDING, a send that
        # does not initiate is refused as it was on the FAILED row.
        from simulate.services.alk_simulate_ingestion import (
            FINISHED_CALL_WRITE_REFUSAL,
        )

        failed_at = self._fail_start(call_execution)
        claimed_at = timezone.now()
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.PENDING, started_at=claimed_at
        )

        response = auth_client.post(
            f"/simulate/call-executions/{call_execution.id}/chat/send-message/",
            {
                "initiate_chat": False,
                "messages": [{"role": "user", "content": "hello"}],
            },
            format="json",
        )

        assert response.status_code == 409, response.content
        assert FINISHED_CALL_WRITE_REFUSAL in str(response.content)
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert call_execution.started_at == claimed_at
        assert call_execution.ended_reason == "provider down"
        assert call_execution.ended_at == failed_at
        assert not ChatMessageModel.objects.filter(
            call_execution=call_execution
        ).exists()

    @requires_ee_usage
    @patch("tfc.temporal.drop_in.decorator.close_old_connections")
    @patch("simulate.tasks.chat_sim.notify_simulation_update")
    @patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async")
    @patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async")
    @patch("simulate.tasks.chat_sim._aggregate_chat_metrics")
    @patch("simulate.services.test_executor.deduct_cost_for_request")
    def test_refused_reinitiate_leaves_every_turn_charged_once(
        self,
        mock_deduct_cost,
        mock_aggregate,
        mock_eval_task,
        mock_monitor_task,
        mock_notify,
        mock_close_connections,
        usage_events,
        auth_client,
        chat_service,
        call_execution,
        organization,
        workspace,
    ):
        started_at = self._start_and_store_turns(
            auth_client, chat_service, call_execution, organization, workspace
        )

        response = self._initiate(auth_client, call_execution)
        assert response.status_code == 409, response.content

        # The real chat-ended store and its charge.
        store_chat_messages(
            call_execution_id=str(call_execution.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            input_messages=[ChatMessage(role=ChatRole.USER, content="Goodbye")],
            output_messages=[ChatMessage(role=ChatRole.ASSISTANT, content="Bye!")],
            chat_ended=True,
            chat_session_id="session-view-123",
            create_timestamp=timezone.now(),
        )

        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED
        assert call_execution.started_at == started_at
        mock_deduct_cost.assert_called_once()
        text_calls = _text_call_events(usage_events)
        assert len(text_calls) == 1
        assert text_calls[0].amount == _token_total(call_execution)
        assert text_calls[0].amount >= self.TURNS * self.TURN_TOKENS
        assert text_calls[0].properties["outcome"] == "completed"
        _assert_attempt_event_id(text_calls, call_execution)


# ============================================================================
# ChatSendMessageView: a call a hosted runner drives is refused
# ============================================================================

# Each way a call is known to be the hosted runner's.
HOSTED_SIGNALS = ("run_job", "runner_marker", "trial", "registration")

# What a client would plant: a tool call sent as the agent's, and its result.
_PLANTED_TURNS = [
    {
        "role": "assistant",
        "content": "Let me look up your order.",
        "tool_calls": [
            {
                "id": "call-planted-1",
                "type": "function",
                "function": {
                    "name": "lookup_order",
                    "arguments": '{"order_id": "42"}',
                },
            }
        ],
    },
    {
        "role": "tool",
        "content": '{"status": "refunded"}',
        "tool_call_id": "call-planted-1",
        "name": "lookup_order",
    },
]


@pytest.mark.integration
@pytest.mark.api
class TestChatSendMessageViewRefusesHostedCalls:
    """A hosted call's turns come only from its runner's receipt: initiate
    and send are both refused before any write, so no assistant or tool turn
    from a client is stored as the agent's, or graded."""

    SESSION = "session-hosted-1"

    @pytest.fixture
    def chat(self):
        """The simulator's chat service, the balance check and the message
        store, stood in, so an unguarded initiate or send would succeed."""
        service = MagicMock()
        service.provider.value = "langgraph"
        service.create_assistant.return_value = CreateAssistantResult(
            success=True, assistant_id="asst-hosted-1"
        )
        service.create_session.return_value = CreateSessionResult(
            success=True, session_id=self.SESSION, messages=[]
        )
        service.get_session.return_value = GetSessionResult(
            success=True, session_id=self.SESSION, status="active", messages=[]
        )

        def send(session_id, messages):
            return SendMessageResult(
                success=True,
                input_messages=messages,
                output_messages=[ChatMessage(role=ChatRole.USER, content="Thanks")],
                message_id="msg-hosted-1",
            )

        service.send_message.side_effect = send
        with (
            patch(
                "simulate.services.chat_sim.ChatServiceManager", return_value=service
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._check_call_balance",
                return_value=(True, 100.0, 10.0, None),
            ),
            patch(
                "simulate.services.chat_sim.get_chat_initial_message",
                return_value=("Hi!", "default_hi"),
            ),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch("simulate.tasks.chat_sim.store_chat_messages.apply_async") as store,
        ):
            yield SimpleNamespace(service=service, store=store)

    @staticmethod
    def _call(signal, run_test, agent_definition, scenario, status, metadata=None):
        """A TEXT call on a running execution, marked hosted by ``signal``
        (``None`` for a native call)."""
        metadata = dict(metadata or {})
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            agent_definition=agent_definition,
        )
        if signal == "run_job":
            _hosted_job(run_test, execution)
        if signal == "runner_marker":
            metadata["external_runner"] = "alk"
        call = _text_call(execution, scenario, status, call_metadata=metadata)
        if signal in ("trial", "registration"):
            # A job with no execution link: only the call's own link marks it.
            job = _hosted_job(run_test, None)
            source = HostedHarnessScenario.no_workspace_objects.create(
                job=job,
                scenario_key="case-1",
                name="Case 1",
                call_execution=call if signal == "registration" else None,
            )
            if signal == "trial":
                HostedHarnessExecution.objects.create(
                    job=job,
                    source_scenario=source,
                    execution_key="case-1-0",
                    trial_index=0,
                    call_execution=call,
                )
        return call

    @staticmethod
    def _post(auth_client, call, body):
        return auth_client.post(
            f"/simulate/call-executions/{call.id}/chat/send-message/",
            body,
            format="json",
        )

    def test_a_native_chat_still_stores_the_sent_turns(
        self, auth_client, chat, run_test, agent_definition, scenario
    ):
        call = self._call(
            None,
            run_test,
            agent_definition,
            scenario,
            CallExecution.CallStatus.ONGOING,
            {"chat_session_id": self.SESSION},
        )

        response = self._post(auth_client, call, {"messages": _PLANTED_TURNS})

        assert response.status_code == 200, response.content
        chat.service.send_message.assert_called_once()
        chat.store.assert_called_once()
        stored_input = chat.store.call_args.kwargs["args"][3]
        assert stored_input[0]["role"] == ChatRole.ASSISTANT
        assert stored_input[0]["tool_calls"][0]["id"] == "call-planted-1"

    @pytest.mark.parametrize("signal", HOSTED_SIGNALS)
    def test_send_to_a_hosted_chat_is_refused_and_stores_nothing(
        self, signal, auth_client, chat, run_test, agent_definition, scenario
    ):
        call = self._call(
            signal,
            run_test,
            agent_definition,
            scenario,
            CallExecution.CallStatus.ONGOING,
            {"chat_session_id": self.SESSION},
        )

        response = self._post(auth_client, call, {"messages": _PLANTED_TURNS})

        if signal == "run_job":
            assert response.status_code == 404, response.content
        else:
            assert response.status_code == 409, response.content
            assert "hosted runner" in str(response.content)
        chat.service.get_session.assert_not_called()
        chat.service.send_message.assert_not_called()
        chat.store.assert_not_called()
        assert not ChatMessageModel.objects.filter(call_execution=call).exists()
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.ONGOING

    @pytest.mark.parametrize("signal", HOSTED_SIGNALS)
    def test_initiate_of_a_pending_hosted_chat_is_refused_before_any_write(
        self, signal, auth_client, chat, run_test, agent_definition, scenario
    ):
        call = self._call(
            signal,
            run_test,
            agent_definition,
            scenario,
            CallExecution.CallStatus.PENDING,
        )

        response = self._post(auth_client, call, {"initiate_chat": True})

        if signal == "run_job":
            assert response.status_code == 404, response.content
        else:
            assert response.status_code == 409, response.content
            assert "hosted runner" in str(response.content)
        chat.service.create_assistant.assert_not_called()
        chat.service.create_session.assert_not_called()
        assert not ChatMessageModel.objects.filter(call_execution=call).exists()
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.PENDING
        assert call.started_at is None
        assert "chat_session_id" not in call.call_metadata


# ============================================================================
# Tests for process_prompt_based_chat_simulations
# ============================================================================


def _prompt_calls(organization, scenario, status, count, created_at):
    """``count`` prompt-based TEXT calls of one organization, one second apart
    from ``created_at``; returns their ids, oldest first."""
    run = RunTest.objects.create(
        name="Prompt run",
        source_type=RunTest.SourceTypes.PROMPT,
        organization=organization,
    )
    execution = TestExecution.objects.create(
        run_test=run,
        status=TestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        total_calls=count,
    )
    ids = []
    for offset in range(count):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=status,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        # created_at is auto_now_add, so the queue order is set afterwards.
        CallExecution.objects.filter(id=call.id).update(
            created_at=created_at + timedelta(seconds=offset)
        )
        ids.append(call.id)
    return ids


@pytest.mark.integration
class TestProcessPromptBasedChatSimulations:
    """One organization's prompt-simulation backlog must never stop other
    organizations' calls from being dispatched."""

    @patch("simulate.tasks.chat_sim.run_single_prompt_chat.apply_async")
    def test_busy_org_backlog_does_not_block_other_org(
        self, mock_dispatch, organization, scenario
    ):
        long_ago = timezone.now() - timedelta(hours=1)
        _prompt_calls(
            organization, scenario, CallExecution.CallStatus.ONGOING, 10, long_ago
        )
        busy_queue = _prompt_calls(
            organization, scenario, CallExecution.CallStatus.REGISTERED, 60, long_ago
        )
        other = Organization.objects.create(name="Second prompt-sim organization")
        (other_call,) = _prompt_calls(
            other, scenario, CallExecution.CallStatus.REGISTERED, 1, timezone.now()
        )

        dispatched = process_prompt_based_chat_simulations._original_func()

        assert dispatched == 1
        mock_dispatch.assert_called_once_with(args=(str(other_call),))
        assert (
            CallExecution.objects.get(id=other_call).status
            == CallExecution.CallStatus.ONGOING
        )
        still_queued = CallExecution.objects.filter(
            id__in=busy_queue, status=CallExecution.CallStatus.REGISTERED
        )
        assert still_queued.count() == 60

    @patch("simulate.tasks.chat_sim.run_single_prompt_chat.apply_async")
    def test_batch_limit_is_shared_between_orgs(
        self, mock_dispatch, monkeypatch, organization, scenario
    ):
        monkeypatch.setenv("PROMPT_SIM_MAX_CONCURRENT_PER_ORG", "100")
        long_ago = timezone.now() - timedelta(hours=1)
        big_queue = _prompt_calls(
            organization, scenario, CallExecution.CallStatus.REGISTERED, 60, long_ago
        )
        other = Organization.objects.create(name="Second prompt-sim organization")
        (other_call,) = _prompt_calls(
            other, scenario, CallExecution.CallStatus.REGISTERED, 1, timezone.now()
        )

        dispatched = process_prompt_based_chat_simulations._original_func()

        assert dispatched == 50
        assert mock_dispatch.call_count == 50
        assert (
            CallExecution.objects.get(id=other_call).status
            == CallExecution.CallStatus.ONGOING
        )
        started = set(
            CallExecution.objects.filter(
                id__in=big_queue, status=CallExecution.CallStatus.ONGOING
            ).values_list("id", flat=True)
        )
        # The big organization still gets every other slot, oldest calls first.
        assert started == set(big_queue[:49])

    @patch("simulate.tasks.chat_sim.run_single_prompt_chat.apply_async")
    def test_per_org_cap_still_applies(self, mock_dispatch, organization, scenario):
        long_ago = timezone.now() - timedelta(hours=1)
        _prompt_calls(
            organization, scenario, CallExecution.CallStatus.ONGOING, 8, long_ago
        )
        queue = _prompt_calls(
            organization, scenario, CallExecution.CallStatus.REGISTERED, 15, long_ago
        )

        dispatched = process_prompt_based_chat_simulations._original_func()

        assert dispatched == 2
        sent = {call.kwargs["args"][0] for call in mock_dispatch.call_args_list}
        assert sent == {str(call_id) for call_id in queue[:2]}
        still_queued = CallExecution.objects.filter(
            id__in=queue, status=CallExecution.CallStatus.REGISTERED
        )
        assert still_queued.count() == 13

    @patch("simulate.tasks.chat_sim.run_single_prompt_chat.apply_async")
    def test_longest_waiting_organisations_fill_the_batch_first(
        self, mock_dispatch, monkeypatch, organization, scenario
    ):
        monkeypatch.setattr("simulate.tasks.chat_sim.PROMPT_SIM_DISPATCH_BATCH_SIZE", 2)
        registered = CallExecution.CallStatus.REGISTERED
        ongoing = CallExecution.CallStatus.ONGOING
        now = timezone.now()
        newest = Organization.objects.create(name="Newest prompt-sim organization")
        middle = Organization.objects.create(name="Middle prompt-sim organization")
        # Queued newest first, so creation order cannot stand in for wait order.
        (newest_call,) = _prompt_calls(
            newest, scenario, registered, 1, now - timedelta(hours=1)
        )
        (middle_call,) = _prompt_calls(
            middle, scenario, registered, 1, now - timedelta(hours=2)
        )
        (oldest_call,) = _prompt_calls(
            organization, scenario, registered, 1, now - timedelta(hours=3)
        )

        dispatched = process_prompt_based_chat_simulations._original_func()

        assert dispatched == 2
        sent = {call.kwargs["args"][0] for call in mock_dispatch.call_args_list}
        assert sent == {str(oldest_call), str(middle_call)}
        assert CallExecution.objects.get(id=oldest_call).status == ongoing
        assert CallExecution.objects.get(id=middle_call).status == ongoing
        assert CallExecution.objects.get(id=newest_call).status == registered

    @patch("simulate.tasks.chat_sim.run_single_prompt_chat.apply_async")
    def test_tied_organisations_are_ordered_by_organization_id(
        self, mock_dispatch, monkeypatch, organization, scenario
    ):
        monkeypatch.setattr("simulate.tasks.chat_sim.PROMPT_SIM_DISPATCH_BATCH_SIZE", 2)
        registered = CallExecution.CallStatus.REGISTERED
        ongoing = CallExecution.CallStatus.ONGOING
        now = timezone.now()
        (oldest_call,) = _prompt_calls(
            organization, scenario, registered, 1, now - timedelta(hours=2)
        )
        high = Organization.objects.create(
            id=uuid.UUID(int=2**128 - 1), name="High-id prompt-sim organization"
        )
        low = Organization.objects.create(
            id=uuid.UUID(int=1), name="Low-id prompt-sim organization"
        )
        # One shared timestamp, so the two organisations really tie.
        tied = now - timedelta(hours=1)
        (high_call,) = _prompt_calls(high, scenario, registered, 1, tied)
        (low_call,) = _prompt_calls(low, scenario, registered, 1, tied)

        dispatched = process_prompt_based_chat_simulations._original_func()

        assert dispatched == 2
        sent = {call.kwargs["args"][0] for call in mock_dispatch.call_args_list}
        assert sent == {str(oldest_call), str(low_call)}
        assert CallExecution.objects.get(id=oldest_call).status == ongoing
        assert CallExecution.objects.get(id=low_call).status == ongoing
        assert CallExecution.objects.get(id=high_call).status == registered


# ============================================================================
# Chat CSAT on a transcript the evaluator refuses as too large
# ============================================================================


@pytest.mark.integration
@pytest.mark.requires_ee
class TestChatCsatTranscriptTooLarge:
    """The evaluator refuses a transcript over its first-message limit before
    any model call. Chat CSAT then shows that reason instead of a blank."""

    @pytest.fixture
    def finished_chat(self, call_execution, organization, workspace):
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.call_metadata = {"eval_started": True, "eval_completed": True}
        call_execution.save(update_fields=["status", "call_metadata"])
        for role, text in (
            (ChatRole.USER, "Here is my whole order history."),
            (ChatRole.ASSISTANT, "Thanks, let me look."),
        ):
            ChatMessageModel.objects.create(
                call_execution=call_execution,
                role=role,
                messages=[text],
                content=[{"role": role.value, "content": text}],
                session_id="test-session-123",
                organization=organization,
                workspace=workspace,
            )
        return call_execution

    @staticmethod
    def _derived_csat(call):
        from simulate.services.scoring_status import (
            derive_call_scoring,
            scoring_input_from_call,
        )

        scoring = derive_call_scoring(
            scoring_input_from_call(call),
            visible_ids=(),
            runnable_ids=(),
            run_status="completed",
            now=timezone.now(),
        )
        return (scoring.csat_status, scoring.csat_reason)

    def test_a_transcript_too_large_to_grade_shows_its_own_reason(self, finished_chat):
        from ee.evals.llm.agent_evaluator.evaluator import (
            AgentEvaluator,
            InputTooLargeNotSent,
        )
        from simulate.utils.chat_simulation import _aggregate_chat_metrics

        with patch.object(
            AgentEvaluator, "run", side_effect=InputTooLargeNotSent()
        ) as evaluate:
            _aggregate_chat_metrics(finished_chat)

        evaluate.assert_called_once()
        # On the in-memory copy, so the caller's later whole-column save keeps it.
        assert finished_chat.call_metadata.get("csat_status") == "skipped"

        from simulate.services.scoring_status import REASON_CSAT_INPUT_TOO_LARGE

        assert finished_chat.call_metadata["csat_error"] == (
            REASON_CSAT_INPUT_TOO_LARGE
        )
        finished_chat.save(update_fields=["call_metadata", "conversation_metrics_data"])

        finished_chat.refresh_from_db()
        assert finished_chat.call_metadata == {
            "eval_started": True,
            "eval_completed": True,
            "csat_status": "skipped",
            "csat_error": REASON_CSAT_INPUT_TOO_LARGE,
        }
        metrics = finished_chat.conversation_metrics_data
        assert metrics["csat_score"] is None
        assert metrics["turn_count"] == 1
        assert finished_chat.overall_score is None
        assert self._derived_csat(finished_chat) == (
            "skipped",
            REASON_CSAT_INPUT_TOO_LARGE,
        )

    def test_a_chat_csat_error_that_is_not_the_refusal_still_records_no_reason(
        self, finished_chat
    ):
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
        from simulate.utils.chat_simulation import _aggregate_chat_metrics

        with patch.object(AgentEvaluator, "run", side_effect=ValueError("boom")):
            _aggregate_chat_metrics(finished_chat)
        finished_chat.save(update_fields=["call_metadata", "conversation_metrics_data"])

        finished_chat.refresh_from_db()
        assert finished_chat.call_metadata == {
            "eval_started": True,
            "eval_completed": True,
        }
        assert finished_chat.conversation_metrics_data["csat_score"] is None
        assert finished_chat.conversation_metrics_data["turn_count"] == 1
        assert self._derived_csat(finished_chat) == ("not_applicable", None)

    def test_a_scored_chat_transcript_records_no_csat_status(self, finished_chat):
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
        from simulate.utils.chat_simulation import _aggregate_chat_metrics

        result = SimpleNamespace(eval_results=[{"data": {"result": "8"}}])
        with patch.object(AgentEvaluator, "run", return_value=result):
            _aggregate_chat_metrics(finished_chat)

        assert finished_chat.conversation_metrics_data["csat_score"] == 8.0
        assert finished_chat.overall_score == 8.0
        assert "csat_status" not in finished_chat.call_metadata
        assert self._derived_csat(finished_chat) == ("succeeded", None)


@pytest.mark.integration
@pytest.mark.api
class TestChatSendMessageViewFinalTurn:
    """The SDK marks the reply that reaches its turn limit with final_turn.
    The platform then ends the chat on that send, so the call completes and is
    scored once instead of staying ongoing until the timeout sweep fails it."""

    @pytest.fixture(autouse=True)
    def running_execution(self, test_execution):
        """The SDK sends turns only while its run is running."""
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.save(update_fields=["status"])

    @pytest.fixture
    def chat_service(self):
        service = MagicMock()
        service.get_session.return_value = GetSessionResult(
            success=True,
            session_id="test-session-123",
            name="Test Session",
            status="active",
            assistant_id="asst-123",
            messages=[],
        )
        service.send_message.return_value = SendMessageResult(
            success=True,
            input_messages=[ChatMessage(role=ChatRole.USER, content="agent reply 50")],
            output_messages=[
                ChatMessage(role=ChatRole.ASSISTANT, content="customer message 51")
            ],
            message_id="msg-50",
            has_chat_ended=False,
        )
        with patch(
            "simulate.services.chat_sim.ChatServiceManager", return_value=service
        ):
            yield service

    @pytest.fixture
    def storage(self):
        """Run storage in-process, and stand in for what it dispatches."""

        def _store(args=(), **_kwargs):
            return store_chat_messages._original_func(*args)

        with (
            patch(
                "simulate.tasks.chat_sim.store_chat_messages.apply_async",
                side_effect=_store,
            ),
            patch("tfc.temporal.drop_in.decorator.close_old_connections"),
            patch("simulate.tasks.chat_sim._aggregate_chat_metrics"),
            patch("simulate.tasks.chat_sim.notify_simulation_update"),
            patch("simulate.services.chat_sim.notify_simulation_update"),
            patch(
                "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
            ) as monitor,
            patch(
                "simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async"
            ) as evals,
        ):
            yield SimpleNamespace(evals=evals, monitor=monitor)

    @staticmethod
    def _send(auth_client, call_execution, **extra):
        return auth_client.post(
            f"/simulate/call-executions/{call_execution.id}/chat/send-message/",
            {
                "messages": [{"role": "user", "content": "agent reply 50"}],
                **extra,
            },
            format="json",
        )

    def test_sdk_final_turn_completes_and_scores_once(
        self, auth_client, chat_service, storage, ongoing_call_execution
    ):
        response = self._send(auth_client, ongoing_call_execution, final_turn=True)

        assert response.status_code == 200, response.content
        assert response.json()["result"]["chat_ended"] is True
        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert "turn limit" in (call.ended_reason or "").lower()
        assert call.call_metadata.get("eval_started") is True
        stored = [
            text
            for texts in ChatMessageModel.objects.filter(
                call_execution=call
            ).values_list("messages", flat=True)
            for text in texts
        ]
        assert "agent reply 50" in stored
        assert "customer message 51" in stored
        storage.evals.assert_called_once_with(args=(str(call.id),))

        # The timeout sweep leaves the completed call alone.
        _backdate(call, created_minutes=31, started_minutes=31)
        monitor_chat_timeout_call_executions._original_func()
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED

    def test_simulator_ending_on_the_final_turn_keeps_its_reason(
        self, auth_client, chat_service, storage, ongoing_call_execution
    ):
        chat_service.send_message.return_value = (
            chat_service.send_message.return_value.model_copy(
                update={"has_chat_ended": True, "ended_reason": "customer said bye"}
            )
        )

        response = self._send(auth_client, ongoing_call_execution, final_turn=True)

        assert response.status_code == 200, response.content
        assert response.json()["result"]["chat_ended"] is True
        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.ended_reason == "customer said bye"
        storage.evals.assert_called_once_with(args=(str(call.id),))

    def test_a_send_without_final_turn_leaves_the_chat_ongoing(
        self, auth_client, chat_service, storage, ongoing_call_execution
    ):
        response = self._send(auth_client, ongoing_call_execution)

        assert response.status_code == 200, response.content
        assert response.json()["result"]["chat_ended"] is False
        call = CallExecution.objects.get(id=ongoing_call_execution.id)
        assert call.status == CallExecution.CallStatus.ONGOING
        storage.evals.assert_not_called()
