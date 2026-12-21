"""Simulation execute and cancel views always dispatch through Temporal.

Verifies that RunTestExecutionView and TestExecutionCancelView dispatch to the
Temporal workflow path without requiring a TEMPORAL_TEST_EXECUTION_ENABLED
feature flag, while preserving hosted-runner precedence and DB fallback when a
Temporal workflow is not found during cancellation.
"""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, RunTest, Scenarios
from simulate.models.test_execution import TestExecution
from simulate.services.test_executor import TestExecutor
from simulate.views.run_test import RunTestExecutionView, TestExecutionCancelView
from tfc.settings import settings as app_settings

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture
def sim_run_test(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Temporal dispatch agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="",
        inbound=True,
        description="Temporal dispatch agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    run_test = RunTest.objects.create(
        name="Temporal dispatch run test",
        description="Temporal dispatch run test",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Temporal dispatch scenario",
        description="Temporal dispatch scenario",
        source="synthetic",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
    )
    run_test.scenarios.add(scenario)
    return run_test, scenario


def test_temporal_flag_removed_from_settings():
    assert not hasattr(app_settings, "TEMPORAL_TEST_EXECUTION_ENABLED")


def test_execute_always_dispatches_to_temporal_without_flag(
    user, sim_run_test, monkeypatch
):
    run_test, scenario = sim_run_test
    monkeypatch.setattr(
        "simulate.views.run_test.app_settings.HOSTED_RUNNER_ENABLED",
        False,
        raising=False,
    )
    start_workflow = MagicMock(return_value="wf-always-temporal")
    monkeypatch.setattr(
        "simulate.temporal.client.start_test_execution_workflow",
        start_workflow,
    )
    legacy_execute = MagicMock(
        side_effect=AssertionError("legacy TestExecutor.execute_test must not run")
    )
    monkeypatch.setattr(TestExecutor, "execute_test", legacy_execute)

    factory = APIRequestFactory()
    request = factory.post(
        f"/simulate/run-tests/{run_test.id}/execute/",
        {"scenario_ids": [str(scenario.id)]},
        format="json",
    )
    force_authenticate(request, user=user)

    response = RunTestExecutionView.as_view()(request, run_test_id=str(run_test.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    start_workflow.assert_called_once()
    legacy_execute.assert_not_called()


def test_execute_preserves_hosted_runner_precedence(user, sim_run_test, monkeypatch):
    run_test, scenario = sim_run_test
    monkeypatch.setattr(
        "simulate.views.run_test.app_settings.HOSTED_RUNNER_ENABLED",
        True,
        raising=False,
    )
    monkeypatch.setattr(
        RunTestExecutionView,
        "_hosted_runner_mode",
        lambda self, rt, test_execution=None: "chat",
    )
    monkeypatch.setattr(
        "simulate.services.alk_simulate_ingestion.precreate_alk_sim_call_executions",
        lambda test_execution: [],
    )
    hosted_start = MagicMock(return_value="wf-hosted-runner")
    native_start = MagicMock(return_value="wf-native")
    monkeypatch.setattr(
        "simulate.temporal.client.start_simulation_runner_workflow",
        hosted_start,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_test_execution_workflow",
        native_start,
    )

    factory = APIRequestFactory()
    request = factory.post(
        f"/simulate/run-tests/{run_test.id}/execute/",
        {"scenario_ids": [str(scenario.id)]},
        format="json",
    )
    force_authenticate(request, user=user)

    response = RunTestExecutionView.as_view()(request, run_test_id=str(run_test.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    hosted_start.assert_called_once()
    native_start.assert_not_called()


def test_cancel_by_execution_id_always_dispatches_to_temporal(
    user, sim_run_test, monkeypatch
):
    run_test, _ = sim_run_test
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.IN_PROGRESS,
        total_scenarios=1,
    )
    cancel_native = MagicMock(return_value=True)
    cancel_hosted = MagicMock(return_value=False)
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_test_execution",
        cancel_native,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_simulation_runner_workflow",
        cancel_hosted,
    )
    legacy_cancel = MagicMock(
        side_effect=AssertionError("legacy TestExecutor.cancel_test must not run")
    )
    monkeypatch.setattr(TestExecutor, "cancel_test", legacy_cancel)

    factory = APIRequestFactory()
    request = factory.post(
        f"/simulate/test-executions/{execution.id}/cancel/",
        {},
        format="json",
    )
    force_authenticate(request, user=user)

    response = TestExecutionCancelView.as_view()(
        request, test_execution_id=str(execution.id)
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    cancel_native.assert_called_once_with(str(execution.id))
    legacy_cancel.assert_not_called()


def test_cancel_by_run_test_id_resolves_latest_execution_and_dispatches_temporal(
    user, sim_run_test, monkeypatch
):
    run_test, _ = sim_run_test
    older = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
    )
    TestExecution.objects.filter(id=older.id).update(
        created_at=timezone.now() - timedelta(minutes=5)
    )
    latest = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.IN_PROGRESS,
        total_scenarios=1,
    )
    cancel_native = MagicMock(return_value=True)
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_test_execution",
        cancel_native,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_simulation_runner_workflow",
        MagicMock(return_value=False),
    )

    factory = APIRequestFactory()
    request = factory.post(
        f"/simulate/run-tests/{run_test.id}/cancel/",
        {},
        format="json",
    )
    force_authenticate(request, user=user)

    response = TestExecutionCancelView.as_view()(request, run_test_id=str(run_test.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    cancel_native.assert_called_once_with(str(latest.id))
