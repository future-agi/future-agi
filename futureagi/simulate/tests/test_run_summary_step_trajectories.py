"""The run calls summary says whether any call carries a step trajectory."""

from __future__ import annotations

import pytest
from rest_framework import status

from simulate.models import CallExecution, Scenarios, TestExecution
from simulate.models.run_test import RunTest

CALLS_URL = "/simulate/v3/test-executions/{}/calls/"


def _make_execution(organization, workspace, *, name: str) -> TestExecution:
    run_test = RunTest.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    return TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )


def _make_call(organization, workspace, execution, call_metadata) -> CallExecution:
    scenario = Scenarios.objects.create(
        name="Checkout flow",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata=call_metadata,
    )


def _summary(auth_client, execution) -> dict:
    response = auth_client.get(CALLS_URL.format(execution.id))
    assert response.status_code == status.HTTP_200_OK
    return response.json()["summary"]


@pytest.mark.django_db
class TestRunSummaryStepTrajectories:
    def test_chat_or_voice_run_without_visual_artifacts_has_none(
        self, auth_client, organization, workspace
    ):
        execution = _make_execution(organization, workspace, name="Chat run")
        _make_call(
            organization,
            workspace,
            execution,
            {"harness_outcome_status": "passed"},
        )

        assert _summary(auth_client, execution)["has_step_trajectories"] is False

    def test_visual_artifacts_without_trajectory_keys_have_none(
        self, auth_client, organization, workspace
    ):
        execution = _make_execution(organization, workspace, name="Browser run")
        _make_call(
            organization,
            workspace,
            execution,
            {"alk_visual_artifacts": {"surface": "browser"}},
        )

        assert _summary(auth_client, execution)["has_step_trajectories"] is False

    @pytest.mark.parametrize("trajectory_key", ["timeline", "rlds_trajectory"])
    def test_a_call_with_a_step_trajectory_marks_the_run(
        self, auth_client, organization, workspace, trajectory_key
    ):
        execution = _make_execution(organization, workspace, name="Visual run")
        _make_call(
            organization,
            workspace,
            execution,
            {"harness_outcome_status": "passed"},
        )
        _make_call(
            organization,
            workspace,
            execution,
            {
                "alk_visual_artifacts": {
                    "surface": "browser",
                    trajectory_key: {"steps": [{"step": 1, "action": "goto"}]},
                }
            },
        )

        assert _summary(auth_client, execution)["has_step_trajectories"] is True

    def test_another_runs_trajectory_does_not_mark_this_run(
        self, auth_client, organization, workspace
    ):
        execution = _make_execution(organization, workspace, name="Chat run")
        _make_call(
            organization,
            workspace,
            execution,
            {"harness_outcome_status": "passed"},
        )
        other = _make_execution(organization, workspace, name="Visual run")
        _make_call(
            organization,
            workspace,
            other,
            {"alk_visual_artifacts": {"timeline": {"steps": []}}},
        )

        assert _summary(auth_client, execution)["has_step_trajectories"] is False
        assert _summary(auth_client, other)["has_step_trajectories"] is True
