"""Coordinate LiveKit voice tool evaluation across the two execution paths."""

from typing import Any

from simulate.models import AgentDefinition, CallExecution, TestExecution
from simulate.services.call_provider import call_agent_provider
from simulate.services.harness_workers import current_reset_token
from simulate.services.scoring_status import locked_call_fields_update


def is_livekit_voice_call(call: CallExecution, execution: TestExecution) -> bool:
    if call.simulation_call_type != CallExecution.SimulationCallType.VOICE:
        return False
    agent = execution.agent_definition or execution.run_test.agent_definition
    return (
        agent is not None
        and agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        and call_agent_provider(call) in ("livekit", "livekit_bridge")
    )


def livekit_tool_input(
    call: CallExecution, execution: TestExecution, expected_reset: str | None = None
) -> tuple[str, list[Any]] | None:
    """Fail closed if the caller cannot grade this attempt or EE is unavailable."""
    try:
        from ee.agenthub.tool_eval_agent.adapters import get_tool_call_adapter
        from ee.voice.services.result_verification import (
            verify_stored_call_result_for_eval,
        )
    except ImportError:
        return None

    if (
        call.test_execution_id != execution.id
        or call.tool_outputs
        or not execution.run_test.enable_tool_evaluation
        or verify_stored_call_result_for_eval(call)
    ):
        return None

    reset = current_reset_token(call.id)
    if expected_reset is not None and reset != expected_reset:
        return None
    return reset, get_tool_call_adapter("livekit").get_tool_call_transcript(call)


def store_livekit_tools(
    call: CallExecution,
    *,
    expected_reset: str | None,
    running: dict[str, Any] | None = None,
) -> bool:
    """Claim the call before charging, or finish only the claim we started."""

    def update(locked: CallExecution) -> bool:
        if (
            locked.test_execution_id != call.test_execution_id
            or locked.started_at != call.started_at
            or locked.agent_version_id != call.agent_version_id
            or locked.provider_call_data != call.provider_call_data
            or (locked.tool_outputs or {}) != (running or {})
        ):
            return False
        if running is None:
            if not isinstance(call.evaluation_data, dict):
                return False
            locked.evaluation_data = {
                **(locked.evaluation_data or {}),
                "tool_column_order": call.evaluation_data["tool_column_order"],
            }
        locked.tool_outputs = call.tool_outputs
        return True

    saved = locked_call_fields_update(
        call.id,
        update,
        update_fields=["tool_outputs", "evaluation_data"]
        if running is None
        else ["tool_outputs"],
        expected_reset=expected_reset,
    )
    return saved is not None
