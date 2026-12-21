"""Unit tests for stranded CallExecution safety-net sweep."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services import stranded_runs_sweep as sweep

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


def _make_scenario(organization, workspace, name: str) -> Scenarios:
    return Scenarios.no_workspace_objects.create(
        name=name,
        source="src",
        organization=organization,
        workspace=workspace,
    )


def _make_execution(
    organization,
    workspace,
    *,
    name: str,
    status: str,
    metadata: dict | None = None,
) -> TestExecution:
    run_test = RunTest.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    return TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=status,
        execution_metadata=metadata or {"result_sink": "native_temporal"},
    )


def _make_call(
    scenario: Scenarios,
    execution: TestExecution,
    *,
    status: str,
    updated_at: datetime,
    ended_at: datetime | None = None,
    transcript_available: bool = False,
) -> CallExecution:
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
        status=status,
        ended_at=ended_at,
        transcript_available=transcript_available,
    )
    CallExecution.no_workspace_objects.filter(id=call.id).update(updated_at=updated_at)
    call.refresh_from_db()
    return call


@pytest.mark.django_db
class TestStrandedCallExecutionsSweep:
    def test_promotes_stranded_call_with_provider_completion_evidence_to_completed(
        self, organization, workspace
    ):
        scenario = _make_scenario(organization, workspace, "Completed Scenario")
        execution = _make_execution(
            organization,
            workspace,
            name="Completed Run With Lagging Call",
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        ended_at = NOW - timedelta(minutes=35)
        call = _make_call(
            scenario,
            execution,
            status=CallExecution.CallStatus.ANALYZING,
            updated_at=NOW - timedelta(minutes=30),
            ended_at=ended_at,
            transcript_available=True,
        )

        with patch.object(
            sweep, "_test_execution_workflow_running", return_value=False
        ):
            counts = sweep.sweep_stranded_call_executions(now=NOW)

        call.refresh_from_db()
        assert counts == {"checked": 1, "completed": 1, "failed": 0, "errors": 0}
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.ended_at == ended_at

    def test_fails_stranded_call_without_completion_evidence(
        self, organization, workspace
    ):
        scenario = _make_scenario(organization, workspace, "Failed Scenario")
        execution = _make_execution(
            organization,
            workspace,
            name="Failed Run With Stuck Call",
            status=TestExecution.ExecutionStatus.FAILED,
        )
        call = _make_call(
            scenario,
            execution,
            status=CallExecution.CallStatus.ONGOING,
            updated_at=NOW - timedelta(minutes=25),
        )

        with patch.object(
            sweep, "_test_execution_workflow_running", return_value=False
        ):
            counts = sweep.sweep_stranded_call_executions(now=NOW)

        call.refresh_from_db()
        assert counts == {"checked": 1, "completed": 0, "failed": 1, "errors": 0}
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.ended_reason == sweep.REASON_CALL_EXEC_STRANDED
        assert call.ended_at == NOW

    def test_skips_live_workflow_sdk_runs_and_recent_calls(
        self, organization, workspace
    ):
        scenario = _make_scenario(organization, workspace, "Skip Scenario")
        live_exec = _make_execution(
            organization,
            workspace,
            name="Live Workflow Run",
            status=TestExecution.ExecutionStatus.RUNNING,
        )
        live_call = _make_call(
            scenario,
            live_exec,
            status=CallExecution.CallStatus.ANALYZING,
            updated_at=NOW - timedelta(hours=2),
            transcript_available=True,
        )

        sdk_exec = _make_execution(
            organization,
            workspace,
            name="SDK Owned Run",
            status=TestExecution.ExecutionStatus.COMPLETED,
            metadata={"result_sink": "sdk"},
        )
        sdk_call = _make_call(
            scenario,
            sdk_exec,
            status=CallExecution.CallStatus.ONGOING,
            updated_at=NOW - timedelta(hours=2),
        )

        recent_exec = _make_execution(
            organization,
            workspace,
            name="Recent Completed Run",
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        recent_call = _make_call(
            scenario,
            recent_exec,
            status=CallExecution.CallStatus.ANALYZING,
            updated_at=NOW - timedelta(minutes=5),
            transcript_available=True,
        )

        with patch.object(
            sweep,
            "_test_execution_workflow_running",
            side_effect=lambda exc, _meta: exc.id == live_exec.id,
        ):
            counts = sweep.sweep_stranded_call_executions(now=NOW)

        live_call.refresh_from_db()
        sdk_call.refresh_from_db()
        recent_call.refresh_from_db()
        assert counts == {"checked": 2, "completed": 0, "failed": 0, "errors": 0}
        assert live_call.status == CallExecution.CallStatus.ANALYZING
        assert sdk_call.status == CallExecution.CallStatus.ONGOING
        assert recent_call.status == CallExecution.CallStatus.ANALYZING
