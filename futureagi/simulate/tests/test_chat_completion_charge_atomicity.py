"""Atomicity and charge-once regression tests for chat call completion billing."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.utils import timezone

from simulate.models import AgentDefinition, Scenarios
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.alk_simulate_ingestion import is_reserved_call_metadata_key
from simulate.services.test_executor import TestExecutor, claim_text_call_charge
from simulate.tasks.chat_sim import store_chat_messages

pytestmark = pytest.mark.django_db


def _make_chat_call(organization, workspace):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        languages=["en"],
        inbound=True,
    )
    sim_agent = SimulatorAgent.objects.create(
        name="Atomic Chat Simulator",
        prompt="You are a helpful assistant.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
    )
    scenario = Scenarios.objects.create(
        name="Atomic Chat Scenario",
        description="Test chat scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        simulator_agent=sim_agent,
    )
    run_test = RunTest.objects.create(
        name="Atomic Chat Run",
        description="Test run for chat atomicity",
        agent_definition=agent,
        simulator_agent=sim_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent,
    )
    return CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        started_at=timezone.now() - timedelta(seconds=10),
        call_metadata={},
    )


def test_chat_completion_and_charge_commit_atomically_and_charge_once(
    organization, workspace
):
    call_exec = _make_chat_call(organization, workspace)
    messages = [
        {"role": "user", "content": "Hello", "token_usage": {"total_tokens": 10}},
        {
            "role": "assistant",
            "content": "Hi there",
            "token_usage": {"total_tokens": 15},
        },
    ]
    with (
        patch("simulate.tasks.chat_sim.notify_simulation_update"),
        patch(
            "simulate.utils.chat_simulation._calculate_csat_score", return_value=None
        ),
        patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async"),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
        patch("simulate.services.test_executor.deduct_cost_for_request") as mock_deduct,
        patch("simulate.services.test_executor.emit_text_call_usage") as mock_emit,
    ):
        store_chat_messages._original_func(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            call_execution_id=str(call_exec.id),
            input_messages=[messages[0]],
            output_messages=[messages[1]],
            chat_ended=True,
            chat_session_id="sess-atomic-1",
            create_timestamp=timezone.now(),
        )
        # Re-running the charge path for the same attempt must not bill twice.
        TestExecutor._deduct_call_cost(call_exec, attempt_messages_only=True)

    call_exec.refresh_from_db()
    assert call_exec.status == CallExecution.CallStatus.COMPLETED
    assert call_exec.call_metadata.get("text_cost_charged_attempt") is not None
    assert mock_deduct.call_count == 1
    assert mock_emit.call_count == 1


def test_failure_between_charge_and_completion_write_rolls_back_both(
    organization, workspace
):
    call_exec = _make_chat_call(organization, workspace)
    messages = [
        {"role": "user", "content": "Hello", "token_usage": {"total_tokens": 10}},
        {
            "role": "assistant",
            "content": "Hi there",
            "token_usage": {"total_tokens": 15},
        },
    ]
    with (
        patch("simulate.tasks.chat_sim.notify_simulation_update"),
        patch(
            "simulate.utils.chat_simulation._calculate_csat_score", return_value=None
        ),
        patch(
            "simulate.tasks.chat_sim.merge_call_metadata_preserving_watermark",
            side_effect=RuntimeError("simulated worker write failure"),
        ),
        patch("simulate.services.test_executor.deduct_cost_for_request"),
        patch("simulate.services.test_executor.emit_text_call_usage"),
    ):
        result = store_chat_messages._original_func(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            call_execution_id=str(call_exec.id),
            input_messages=[messages[0]],
            output_messages=[messages[1]],
            chat_ended=True,
            chat_session_id="sess-atomic-2",
            create_timestamp=timezone.now(),
        )

    assert result is None
    call_exec.refresh_from_db()
    # Both completion status AND charge-once marker must be rolled back.
    assert call_exec.status == CallExecution.CallStatus.ONGOING
    assert "text_cost_charged_attempt" not in (call_exec.call_metadata or {})


def test_claim_text_call_charge_blocks_duplicate_attempt_and_allows_new_attempt(
    organization, workspace
):
    call_exec = _make_chat_call(organization, workspace)
    assert claim_text_call_charge(call_exec) is True
    assert claim_text_call_charge(call_exec) is False

    # A genuine rerun starts at a new timestamp and gets a fresh billing slot.
    call_exec.started_at = timezone.now() + timedelta(seconds=30)
    call_exec.save(update_fields=["started_at"])
    assert claim_text_call_charge(call_exec) is True
    assert claim_text_call_charge(call_exec) is False


def test_text_cost_charged_attempt_is_reserved_call_metadata_key():
    assert is_reserved_call_metadata_key("text_cost_charged_attempt") is True


def test_legacy_charge_db_error_savepoint_does_not_abort_completion(
    organization, workspace
):
    call_exec = _make_chat_call(organization, workspace)
    messages = [
        {"role": "user", "content": "Hello", "token_usage": {"total_tokens": 10}},
        {
            "role": "assistant",
            "content": "Hi there",
            "token_usage": {"total_tokens": 15},
        },
    ]
    with (
        patch("simulate.tasks.chat_sim.notify_simulation_update"),
        patch(
            "simulate.utils.chat_simulation._calculate_csat_score", return_value=None
        ),
        patch("simulate.tasks.chat_sim._run_simulate_evaluations_task.apply_async"),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
        patch(
            "simulate.services.test_executor.deduct_cost_for_request",
            side_effect=DatabaseError("simulated legacy charge db failure"),
        ),
        patch("simulate.services.test_executor.emit_text_call_usage") as mock_emit,
    ):
        result = store_chat_messages._original_func(
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            call_execution_id=str(call_exec.id),
            input_messages=[messages[0]],
            output_messages=[messages[1]],
            chat_ended=True,
            chat_session_id="sess-atomic-savepoint",
            create_timestamp=timezone.now(),
        )

    assert result is True
    call_exec.refresh_from_db()
    assert call_exec.status == CallExecution.CallStatus.COMPLETED
    assert mock_emit.call_count == 1
