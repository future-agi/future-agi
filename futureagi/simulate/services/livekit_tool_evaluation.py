"""Coordinate LiveKit voice tool evaluation across the two execution paths."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import uuid4

from django.db import DatabaseError, transaction
from django.utils import timezone

from simulate.models import AgentDefinition, CallExecution, TestExecution
from simulate.services.call_provider import call_agent_provider
from simulate.services.execution_metadata import (
    append_tool_columns_to_execution_metadata,
)
from simulate.services.harness_run_evals import parse_stamp
from simulate.services.harness_workers import current_reset_token
from simulate.services.scoring_status import (
    EVAL_PROGRESS_KEY,
    SCORING_JOB_TIMEOUT,
    locked_call_fields_update,
)


class LiveKitToolPreparationError(Exception):
    """The pre-billing transaction failed and can be retried."""


def is_livekit_voice_call(call: CallExecution, execution: TestExecution) -> bool:
    if call.simulation_call_type != CallExecution.SimulationCallType.VOICE:
        return False
    agent = execution.agent_definition or execution.run_test.agent_definition
    return (
        agent is not None
        and agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        and call_agent_provider(call) in ("livekit", "livekit_bridge")
    )


def _can_prepare(call: CallExecution) -> bool:
    """Recover only legacy placeholders whose column registration never finished."""
    outputs = call.tool_outputs
    if not outputs:
        return True
    if not isinstance(outputs, dict) or not all(
        isinstance(row, dict)
        and row.get("status") == "running"
        and "claim_id" not in row
        for row in outputs.values()
    ):
        return False

    # A timeout alone cannot prove the judge has not already been charged.
    progress = parse_stamp((call.call_metadata or {}).get(EVAL_PROGRESS_KEY))
    cutoff = timezone.now() - SCORING_JOB_TIMEOUT
    if call.updated_at >= cutoff or (progress and progress >= cutoff):
        return False
    columns = (call.evaluation_data or {}).get("tool_column_order")
    if not isinstance(columns, list):
        return False
    pending = {
        col["id"]: col.get("column_name") or col.get("columnName")
        for col in columns
        if isinstance(col, dict)
        and col.get("type") == "tool_evaluation"
        and isinstance(col.get("id"), str)
    }
    if len(pending) != len(columns) or pending != {
        key: row.get("name") for key, row in outputs.items()
    }:
        return False
    registered = (call.test_execution.execution_metadata or {}).get(
        "column_order"
    ) or []
    names = {
        col.get("column_name") or col.get("columnName")
        for col in registered
        if isinstance(col, dict) and col.get("type") == "tool_evaluation"
    }
    return any(name and name not in names for name in pending.values())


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
        or not _can_prepare(call)
        or not execution.run_test.enable_tool_evaluation
        or verify_stored_call_result_for_eval(call)
    ):
        return None

    reset = current_reset_token(call.id)
    if expected_reset is not None and reset != expected_reset:
        return None
    messages = get_tool_call_adapter("livekit").get_tool_call_transcript(call)
    if call.tool_outputs:
        if not messages:
            return None
        call.tool_outputs = {}
    return reset, messages


def prepare_livekit_tools(
    call: CallExecution,
    execution: TestExecution,
    new_columns: Sequence[Mapping[str, object]],
    expected_reset: str,
) -> bool:
    """Publish the claim and its columns together, before any billable work."""
    claim_id = str(uuid4())
    for row in (call.tool_outputs or {}).values():
        row["claim_id"] = claim_id
    try:
        with transaction.atomic():
            if not store_livekit_tools(call, expected_reset=expected_reset):
                return False
            if new_columns:
                append_tool_columns_to_execution_metadata(execution, new_columns)
    except (DatabaseError, RuntimeError):
        # Django rolls back the database, not the caller's in-memory objects.
        call.refresh_from_db(fields=["tool_outputs", "evaluation_data"])
        execution.refresh_from_db(fields=["execution_metadata"])
        raise LiveKitToolPreparationError(
            "Could not prepare LiveKit tool evaluation"
        ) from None
    return True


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
            or (running is not None and locked.tool_outputs != running)
            or (running is None and not _can_prepare(locked))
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
        else ["tool_outputs", "updated_at"],
        expected_reset=expected_reset,
    )
    return saved is not None
