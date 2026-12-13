"""Real-user HTTP and service tests for mapping retiring chat assistant models."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import AgentDefinition, Scenarios
from simulate.models.chat_simulator import ChatSimulatorAssistant, ChatSimulatorSession
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services import chat_constants
from simulate.services.futureagi_chat.service import (
    FutureAGIChatService,
    resolve_chat_assistant_model,
)
from simulate.services.types.chat import CreateAssistantInput

LLM_CLS_TARGET = "simulate.services.futureagi_chat.llm_client.LLM"
PROVIDER_LOOKUP_TARGET = (
    "simulate.services.futureagi_chat.llm_client.ModelConfigs.get_provider"
)
PROVIDER_SETTING_TARGET = (
    "simulate.services.chat_service_manager.CHAT_SIMULATION_PROVIDER"
)
STORE_TASK_TARGET = "simulate.tasks.chat_sim.store_chat_messages.apply_async"
BALANCE_CHECK_TARGET = (
    "simulate.services.test_executor.TestExecutor._check_call_balance"
)
INIT_MSG_TARGET = "simulate.services.chat_sim.get_chat_initial_message"
NOTIFY_TARGET = "simulate.services.chat_sim.notify_simulation_update"
SUCCESSOR_MODEL = "vertex_ai/gemini-4-hydrogen"


def _fake_llm_response(content: str, *, model: str, total_tokens: int = 15):
    message = SimpleNamespace(content=content, tool_calls=None)
    usage = SimpleNamespace(
        prompt_tokens=6,
        completion_tokens=max(total_tokens - 6, 0),
        total_tokens=total_tokens,
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=usage,
        model=model,
    )


def _create_chat_call_fixture(
    organization,
    workspace,
    *,
    stored_model: str | None = None,
    execution_status: str = TestExecution.ExecutionStatus.RUNNING,
    call_status: str = CallExecution.CallStatus.ONGOING,
):
    agent_def = AgentDefinition.objects.create(
        agent_name="Chat Support Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567890",
        inbound=True,
        description="Support chat agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator_agent = SimulatorAgent.objects.create(
        name="Customer Persona",
        prompt="You are a customer asking about an order.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
    )
    scenario = Scenarios.objects.create(
        name="Order Status",
        description="Customer checks order status",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_def,
        simulator_agent=simulator_agent,
    )
    run_test = RunTest.objects.create(
        name="Chat Simulation Run",
        description="Chat run",
        agent_definition=agent_def,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        status=execution_status,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent_def,
    )
    call_execution = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=call_status,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={},
    )
    if stored_model is None:
        return call_execution, None, None

    assistant = ChatSimulatorAssistant.objects.create(
        name="Stored Persona",
        system_prompt="You are a customer contacting support.",
        model=stored_model,
        temperature=0.2,
        max_tokens=800,
        organization=organization,
        workspace=workspace,
    )
    session = ChatSimulatorSession.objects.create(
        assistant=assistant,
        messages=[{"role": "user", "content": "Hi, I need help with my order."}],
        call_execution=call_execution,
        organization=organization,
        workspace=workspace,
    )
    call_execution.assistant_id = str(assistant.id)
    call_execution.call_metadata = {
        "chat_session_id": str(session.id),
        "simulation_assistant_id": str(assistant.id),
        "chat_provider": "futureagi",
    }
    call_execution.save(update_fields=["assistant_id", "call_metadata"])
    return call_execution, assistant, session


@pytest.mark.unit
class TestResolveChatAssistantModel:
    def test_stored_model_follows_platform_rollout(self):
        stored = "vertex_ai/gemini-3.8-flash"
        configured = chat_constants.FUTUREAGI_CHAT_MODEL
        retiring = {"gemini-3.7-flash", "gemini-3.8-flash"}
        resolved = resolve_chat_assistant_model(stored)
        if configured.strip().lower().rsplit("/", 1)[-1] in retiring:
            assert resolved == stored
        else:
            assert resolved == configured
            assert resolved.strip().lower().rsplit("/", 1)[-1] not in retiring

    @pytest.mark.parametrize(
        ("stored_model", "fallback"),
        [
            ("vertex_ai/gemini-3.8-flash", "vertex_ai/gemini-3.7-flash"),
            ("gemini-3.7-flash", " Gemini/Gemini-3.8-Flash "),
        ],
    )
    def test_retiring_default_preserves_stored_model(self, stored_model, fallback):
        resolved = resolve_chat_assistant_model(stored_model, default_model=fallback)
        assert resolved == stored_model

    @pytest.mark.parametrize(
        "stored_model",
        [
            "vertex_ai/gemini-3.8-flash",
            "gemini-3.8-flash",
            "gemini/gemini-3.8-flash",
            "  Vertex_AI/Gemini-3.8-Flash  ",
            "vertex_ai/gemini-3.7-flash",
            "gemini-3.7-flash",
            "gemini/gemini-3.7-flash",
            "  GEMINI-3.7-FLASH ",
            "",
            "   ",
            None,
        ],
    )
    def test_retired_and_blank_models_map_to_current_platform_default(
        self, monkeypatch, stored_model
    ):
        monkeypatch.setattr(chat_constants, "FUTUREAGI_CHAT_MODEL", SUCCESSOR_MODEL)
        assert resolve_chat_assistant_model(stored_model) == SUCCESSOR_MODEL

    @pytest.mark.parametrize(
        "stored_model",
        [
            "gpt-5.1",
            "gpt-4o",
            SUCCESSOR_MODEL,
            "vertex_ai/gemini-2.5-flash",
            "vertex_ai/gemini-2.5-pro",
            "vertex_ai/gemini-3.8-flash-tts",
            "openrouter/google/gemini-3.8-flash",
        ],
    )
    def test_explicit_non_retiring_models_are_preserved(
        self, monkeypatch, stored_model
    ):
        monkeypatch.setattr(chat_constants, "FUTUREAGI_CHAT_MODEL", SUCCESSOR_MODEL)
        assert resolve_chat_assistant_model(stored_model) == stored_model


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestChatSendMessageRetiredModelMappingAPI:
    @pytest.mark.parametrize(
        "stored_model",
        [
            "vertex_ai/gemini-3.8-flash",
            "gemini-3.8-flash",
            "gemini/gemini-3.8-flash",
            "vertex_ai/gemini-3.7-flash",
            "gemini-3.7-flash",
            "gemini/gemini-3.7-flash",
        ],
    )
    def test_http_send_message_remaps_stored_retired_model_end_to_end(
        self, auth_client, organization, workspace, monkeypatch, stored_model
    ):
        replacement_model = "vertex_ai/gemini-2.5-flash"
        monkeypatch.setattr(chat_constants, "FUTUREAGI_CHAT_MODEL", replacement_model)
        monkeypatch.setattr(PROVIDER_SETTING_TARGET, "futureagi")
        call_execution, assistant, session = _create_chat_call_fixture(
            organization,
            workspace,
            stored_model=stored_model,
        )
        url = f"/simulate/call-executions/{call_execution.id}/chat/send-message/"
        payload = {
            "messages": [{"role": "user", "content": "Sure, what is your order ID?"}]
        }
        fake_reply = _fake_llm_response(
            "Thanks, my order id is ORD-42.",
            model=replacement_model,
            total_tokens=15,
        )

        with (
            patch(LLM_CLS_TARGET) as mock_llm_cls,
            patch(STORE_TASK_TARGET) as mock_store_task,
        ):
            mock_llm_cls.return_value._get_completion_with_tools.return_value = (
                fake_reply
            )
            response = auth_client.post(url, payload, format="json")

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["status"] is True
        assert body["result"]["chat_ended"] is False
        assert body["result"]["output_message"] == [
            {"role": "user", "content": "Thanks, my order id is ORD-42."}
        ]
        assert len(body["result"]["message_history"]) == 3

        mock_llm_cls.assert_called_once()
        llm_kwargs = mock_llm_cls.call_args.kwargs
        assert llm_kwargs["model_name"] == replacement_model
        assert llm_kwargs["provider"] == "vertex_ai"
        mock_store_task.assert_called_once()

        session.refresh_from_db()
        assert session.messages[-1] == {
            "role": "user",
            "content": "Thanks, my order id is ORD-42.",
        }
        assert session.total_tokens == 15
        assistant.refresh_from_db()
        assert assistant.model == stored_model

    @pytest.mark.parametrize(
        "stored_model",
        [
            "vertex_ai/gemini-3.8-flash",
            "vertex_ai/gemini-3.7-flash",
        ],
    )
    def test_http_send_message_remaps_to_gemini_4_on_initial_and_retry_calls(
        self, auth_client, organization, workspace, monkeypatch, stored_model
    ):
        monkeypatch.setattr(chat_constants, "FUTUREAGI_CHAT_MODEL", SUCCESSOR_MODEL)
        monkeypatch.setattr(PROVIDER_SETTING_TARGET, "futureagi")
        call_execution, _assistant, session = _create_chat_call_fixture(
            organization,
            workspace,
            stored_model=stored_model,
        )
        url = f"/simulate/call-executions/{call_execution.id}/chat/send-message/"
        payload = {"messages": [{"role": "user", "content": "How can I assist you?"}]}
        first_empty = _fake_llm_response("   ", model=SUCCESSOR_MODEL, total_tokens=6)
        retry_reply = _fake_llm_response(
            "My order number is ORD-99.",
            model=SUCCESSOR_MODEL,
            total_tokens=14,
        )

        with (
            patch(PROVIDER_LOOKUP_TARGET, return_value="vertex_ai"),
            patch(LLM_CLS_TARGET) as mock_llm_cls,
            patch(STORE_TASK_TARGET),
        ):
            mock_llm_cls.return_value._get_completion_with_tools.side_effect = [
                first_empty,
                retry_reply,
            ]
            response = auth_client.post(url, payload, format="json")

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["status"] is True
        assert body["result"]["output_message"] == [
            {"role": "user", "content": "My order number is ORD-99."}
        ]
        assert mock_llm_cls.call_count == 2
        called_models = [c.kwargs["model_name"] for c in mock_llm_cls.call_args_list]
        assert called_models == [SUCCESSOR_MODEL, SUCCESSOR_MODEL]
        session.refresh_from_db()
        assert session.total_tokens == 20

    @pytest.mark.parametrize(
        ("stored_model", "expected_provider"),
        [
            ("gpt-5.1", "openai"),
            ("vertex_ai/gemini-2.5-pro", "vertex_ai"),
        ],
    )
    def test_http_send_message_preserves_explicit_non_retiring_model(
        self,
        auth_client,
        organization,
        workspace,
        monkeypatch,
        stored_model,
        expected_provider,
    ):
        monkeypatch.setattr(chat_constants, "FUTUREAGI_CHAT_MODEL", SUCCESSOR_MODEL)
        monkeypatch.setattr(PROVIDER_SETTING_TARGET, "futureagi")
        call_execution, _assistant, _session = _create_chat_call_fixture(
            organization,
            workspace,
            stored_model=stored_model,
        )
        url = f"/simulate/call-executions/{call_execution.id}/chat/send-message/"
        payload = {"messages": [{"role": "user", "content": "Checking your request."}]}
        fake_reply = _fake_llm_response("Got it, thanks.", model=stored_model)

        with patch(LLM_CLS_TARGET) as mock_llm_cls, patch(STORE_TASK_TARGET):
            mock_llm_cls.return_value._get_completion_with_tools.return_value = (
                fake_reply
            )
            response = auth_client.post(url, payload, format="json")

        assert response.status_code == 200, response.content
        mock_llm_cls.assert_called_once()
        assert mock_llm_cls.call_args.kwargs["model_name"] == stored_model
        assert mock_llm_cls.call_args.kwargs["provider"] == expected_provider

    def test_http_initiate_chat_and_create_assistant_avoid_retired_models(
        self, auth_client, organization, workspace, monkeypatch
    ):
        monkeypatch.setattr(chat_constants, "FUTUREAGI_CHAT_MODEL", SUCCESSOR_MODEL)
        monkeypatch.setattr(PROVIDER_SETTING_TARGET, "futureagi")
        call_execution, _assistant, _session = _create_chat_call_fixture(
            organization,
            workspace,
            stored_model=None,
            execution_status=TestExecution.ExecutionStatus.PENDING,
            call_status=CallExecution.CallStatus.PENDING,
        )
        url = f"/simulate/call-executions/{call_execution.id}/chat/send-message/"

        with (
            patch(BALANCE_CHECK_TARGET, return_value=(True, 100.0, 10.0, None)),
            patch(INIT_MSG_TARGET, return_value=("Hi!", "default_hi")),
            patch(NOTIFY_TARGET),
        ):
            response = auth_client.post(url, {"initiate_chat": True}, format="json")

        assert response.status_code == 200, response.content
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        created_assistant = ChatSimulatorAssistant.objects.get(
            id=call_execution.assistant_id
        )
        assert created_assistant.model == SUCCESSOR_MODEL

        service = FutureAGIChatService(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )
        for requested in (
            "vertex_ai/gemini-3.8-flash",
            "vertex_ai/gemini-3.7-flash",
            "gemini-3.8-flash",
            None,
        ):
            created = service.create_assistant(
                CreateAssistantInput(
                    name="Persona",
                    system_prompt="You are a customer.",
                    model=requested,
                )
            )
            assert created.success is True
            assert created.provider_data == {"model": SUCCESSOR_MODEL}
            row = ChatSimulatorAssistant.objects.get(id=created.assistant_id)
            assert row.model == SUCCESSOR_MODEL

        explicit = service.create_assistant(
            CreateAssistantInput(
                name="Explicit Persona",
                system_prompt="You are a customer.",
                model="gpt-5.1",
            )
        )
        assert explicit.success is True
        assert explicit.provider_data == {"model": "gpt-5.1"}
        explicit_row = ChatSimulatorAssistant.objects.get(id=explicit.assistant_id)
        assert explicit_row.model == "gpt-5.1"
