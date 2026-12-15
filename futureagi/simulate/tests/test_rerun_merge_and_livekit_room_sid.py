"""Regression tests for rerun coordinator finished-call relaunch and LiveKit room_sid filtering."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ee.voice.temporal.workflows.call_execution_workflow import CallExecutionWorkflow
from simulate.temporal.workflows import rerun_coordinator_workflow
from simulate.temporal.workflows.rerun_coordinator_workflow import (
    CallCompletedSignal,
    MergeCallsSignal,
    RerunCoordinatorInput,
    RerunCoordinatorWorkflow,
)
from simulate.views import livekit_api


@pytest.mark.asyncio
async def test_rerun_coordinator_relaunches_finished_call_on_merge_calls(monkeypatch):
    monkeypatch.setattr(
        rerun_coordinator_workflow.workflow,
        "logger",
        SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
    )
    wf = RerunCoordinatorWorkflow()
    inp = RerunCoordinatorInput(
        test_execution_id="exec-1",
        call_execution_ids=["call-x", "call-y"],
        org_id="org-1",
        workspace_id="ws-1",
        rerun_id="rerun-1",
        eval_only=False,
    )
    wf._initialize_from_input(inp)
    assert wf._total_calls == 2
    assert len(wf._pending_calls) == 2

    # Simulate initial batch launch and completion of call-x while call-y is still running.
    wf._pending_calls = []
    wf._launched_calls = 2
    await wf.call_completed(
        CallCompletedSignal(call_id="call-x", status="COMPLETED", failed=False)
    )
    assert wf._completed_calls == 1
    assert not wf._is_complete()

    # Re-running call-x while the coordinator is still active must queue it again.
    await wf.merge_calls(
        MergeCallsSignal(call_execution_ids=["call-x"], eval_only=False)
    )
    assert wf._total_calls == 3
    assert ("call-x", False) in wf._pending_calls

    # Re-merging an already pending/in-flight call-x or call-y is still deduplicated.
    await wf.merge_calls(
        MergeCallsSignal(call_execution_ids=["call-x", "call-y"], eval_only=True)
    )
    assert wf._total_calls == 3

    # Workflow must not be complete when only call-y finishes; the relaunched call-x is pending.
    await wf.call_completed(
        CallCompletedSignal(call_id="call-y", status="COMPLETED", failed=False)
    )
    assert not wf._is_complete()

    # Once relaunched call-x completes, coordinator reaches completion.
    await wf.call_completed(
        CallCompletedSignal(call_id="call-x", status="COMPLETED", failed=False)
    )
    assert wf._is_complete()


@pytest.mark.asyncio
async def test_livekit_room_finished_ignores_mismatched_room_sid():
    event = SimpleNamespace(
        room=SimpleNamespace(
            name="call_11111111-1111-1111-1111-111111111111",
            sid="RM_STALE_ATTEMPT_1",
            creation_time=1700000000,
        )
    )
    config = {
        "provider_call_data": {
            "livekit": {
                "workflow_id": "call-exec-abc123",
                "room_sid": "RM_ACTIVE_ATTEMPT_2",
            }
        },
        "ended_reason": "",
    }
    with (
        patch.object(
            livekit_api.CallExecutionRepository,
            "get_call_config",
            new=AsyncMock(return_value=config),
        ),
        patch.object(
            livekit_api.CallExecutionRepository,
            "update_lifecycle",
            new=AsyncMock(),
        ) as mock_update,
        patch.object(
            livekit_api,
            "_signal_temporal",
            new=AsyncMock(),
        ) as mock_signal,
    ):
        await livekit_api._handle_room_finished(event)

    mock_update.assert_not_awaited()
    mock_signal.assert_not_awaited()


@pytest.mark.asyncio
async def test_call_execution_workflow_ignores_stale_room_sid_signal():
    wf = CallExecutionWorkflow()

    # Attempt 1 fails after creating RM_A; stale call_ended arrives before attempt 2 finishes.
    await wf.call_ended(
        status="COMPLETED",
        duration_seconds=1,
        end_reason="room_deleted",
        room_sid="RM_A",
    )
    assert wf._call_ended is True

    # Attempt 2 succeeds with RM_B -> entering monitoring clears stale RM_A signal.
    wf._prepare_livekit_monitoring("RM_B")
    assert wf._call_ended is False

    # A late stale signal for RM_A arriving during monitoring is ignored.
    await wf.call_ended(
        status="COMPLETED",
        duration_seconds=1,
        end_reason="room_deleted",
        room_sid="RM_A",
    )
    assert wf._call_ended is False

    # Genuine signal for RM_B ends monitoring.
    await wf.call_ended(
        status="COMPLETED",
        duration_seconds=42,
        end_reason="call_completed",
        room_sid="RM_B",
    )
    assert wf._call_ended is True
    assert wf._call_ended_duration == 42


@pytest.mark.asyncio
async def test_livekit_room_finished_signals_when_room_sid_matches():
    event = SimpleNamespace(
        room=SimpleNamespace(
            name="call_11111111-1111-1111-1111-111111111111",
            sid="RM_ACTIVE_ATTEMPT_2",
            creation_time=1700000000,
        )
    )
    config = {
        "provider_call_data": {
            "livekit": {
                "workflow_id": "call-exec-1111",
                "room_sid": "RM_ACTIVE_ATTEMPT_2",
            }
        },
        "ended_reason": "",
    }
    with (
        patch.object(
            livekit_api.CallExecutionRepository,
            "get_call_config",
            new=AsyncMock(return_value=config),
        ),
        patch.object(
            livekit_api.CallExecutionRepository,
            "update_lifecycle",
            new=AsyncMock(),
        ) as mock_update,
        patch.object(
            livekit_api,
            "_signal_temporal",
            new=AsyncMock(),
        ) as mock_signal,
    ):
        await livekit_api._handle_room_finished(event)

    mock_update.assert_awaited_once()
    mock_signal.assert_awaited_once()
    assert mock_signal.await_args.kwargs.get("room_sid") == "RM_ACTIVE_ATTEMPT_2"
