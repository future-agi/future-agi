"""A run test start uses only a simulator agent of the run test's own scope.

A requested simulator agent must belong to the run test's organization and,
when the run test has a workspace, be inside that workspace's scope
(``workspace_scope_q``). For any other id the execute endpoint answers 404 on
the Temporal and hosted runner paths, the ALK start answers 400 as for a
missing agent, and the test executor uses the run test's own agent. The
components PATCH assigns only an agent of that scope.

Requests come from an organization Owner with no workspace, as authentication
leaves one: no workspace is bound for the model managers, so the scope comes
only from the lookups under test. The test executor runs with no request and
no workspace bound, as a worker does.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.workspace import Workspace
from accounts.tests.legacy_org_helpers import org_with_workspace
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, RunTest, Scenarios, SimulatorAgent
from simulate.models.agent_version import AgentVersion
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.views.alk_simulate_ingestion import ALKSimulateIngestionViewSet
from simulate.views.run_test import RunTestComponentsUpdateView, RunTestExecutionView
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

# Agents outside the run test's scope: one of another organization, and one of
# another workspace of the run test's organization.
OUTSIDE_RUN_SCOPE = ("other_organization", "other_workspace")


def _workspace(organization, creator, label):
    return Workspace.objects.create(
        name=f"Synthetic {label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


def _simulator_agent(organization, workspace, label):
    return SimulatorAgent.objects.create(
        name=f"Synthetic simulator {label}",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="synthetic",
        model="gpt-4o",
        initial_message="Hi!",
        organization=organization,
        workspace=workspace,
    )


def _organization_wide_agent(scope):
    """An agent of the run test's organization with no workspace."""
    # Saving assigns the bound workspace to a row without one.
    clear_workspace_context()
    agent = _simulator_agent(scope.org, None, "organization wide")
    assert agent.workspace_id is None
    return agent


@pytest.fixture
def scope(organization, user):
    """A chat run test in a non-default workspace of the organization, with
    its own simulator agent, a second agent of that workspace, an agent of
    another workspace of the organization and an agent of another
    organization."""
    run_workspace = _workspace(organization, user, "run")
    other_workspace = _workspace(organization, user, "other")
    other_organization, other_organization_workspace = org_with_workspace(
        "Synthetic other organization"
    )
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"Synthetic chat agent {uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Synthetic chat agent",
        organization=organization,
        workspace=run_workspace,
        languages=["en"],
    )
    agent_version = AgentVersion.objects.create(
        agent_definition=agent_definition,
        organization=organization,
        workspace=run_workspace,
        version_number=1,
        status=AgentVersion.StatusChoices.ACTIVE,
        description="v1",
        configuration_snapshot={
            "agent_type": AgentDefinition.AgentTypeChoices.TEXT,
            "inbound": True,
        },
    )
    own = _simulator_agent(organization, run_workspace, "own")
    run_test = RunTest.objects.create(
        name=f"Synthetic run {uuid.uuid4().hex[:6]}",
        description="Synthetic run",
        organization=organization,
        workspace=run_workspace,
        agent_definition=agent_definition,
        agent_version=agent_version,
        simulator_agent=own,
    )
    scenario = Scenarios.objects.create(
        name="Synthetic scenario",
        description="Synthetic scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=run_workspace,
        agent_definition=agent_definition,
        simulator_agent=own,
        status=StatusType.COMPLETED.value,
    )
    run_test.scenarios.add(scenario)
    return SimpleNamespace(
        org=organization,
        user=user,
        run_test=run_test,
        scenario=scenario,
        own=own,
        in_scope=_simulator_agent(organization, run_workspace, "in scope"),
        other_workspace=_simulator_agent(
            organization, other_workspace, "other workspace"
        ),
        other_organization=_simulator_agent(
            other_organization, other_organization_workspace, "other organization"
        ),
    )


def _call(view, method, path, user, organization, data, **view_kwargs):
    """Call ``view`` as authentication leaves a request from an organization
    Owner with no workspace: the organization on the request and in the
    request context, and no workspace."""
    clear_workspace_context()
    request = getattr(APIRequestFactory(), method)(path, data, format="json")
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    set_workspace_context(workspace=None, organization=organization, user=user)
    try:
        return view(request, **view_kwargs)
    finally:
        clear_workspace_context()


def _execute(scope, **data):
    return _call(
        RunTestExecutionView.as_view(),
        "post",
        f"/simulate/run-tests/{scope.run_test.id}/execute/",
        scope.user,
        scope.org,
        {"scenario_ids": [str(scope.scenario.id)], **data},
        run_test_id=scope.run_test.id,
    )


def _alk_start(scope, **data):
    return _call(
        ALKSimulateIngestionViewSet.as_view({"post": "start_test_execution"}),
        "post",
        f"/simulate/api/alk-simulate/run-tests/{scope.run_test.id}/test-executions/",
        scope.user,
        scope.org,
        data,
        run_test_id=str(scope.run_test.id),
    )


def _patch_components(scope, simulator_agent):
    return _call(
        RunTestComponentsUpdateView.as_view(),
        "patch",
        f"/simulate/run-tests/{scope.run_test.id}/components/",
        scope.user,
        scope.org,
        {"simulator_agent_id": str(simulator_agent.id)},
        run_test_id=scope.run_test.id,
    )


def _executions(scope):
    return SimTestExecution.no_workspace_objects.filter(run_test=scope.run_test)


@pytest.fixture(params=["temporal", "hosted_runner"])
def execute_path(request, monkeypatch):
    """One execute path: its view method, and its workflow start stood in for."""
    hosted = request.param == "hosted_runner"
    monkeypatch.setattr(
        "simulate.views.run_test.app_settings.HOSTED_RUNNER_ENABLED",
        hosted,
        raising=False,
    )
    monkeypatch.setattr(
        "simulate.views.run_test.app_settings.TEMPORAL_TEST_EXECUTION_ENABLED",
        True,
        raising=False,
    )
    if hosted:
        monkeypatch.setattr(
            RunTestExecutionView,
            "_hosted_runner_mode",
            lambda self, run_test, test_execution=None: "chat",
        )
        monkeypatch.setattr(
            "simulate.services.alk_simulate_ingestion.precreate_alk_sim_call_executions",
            lambda test_execution: [],
        )
        target = "simulate.temporal.client.start_simulation_runner_workflow"
    else:
        target = "simulate.temporal.client.start_test_execution_workflow"
    start = MagicMock(return_value=f"wf-{request.param}")
    monkeypatch.setattr(target, start)
    return SimpleNamespace(
        start=start,
        method="_execute_with_hosted_runner" if hosted else "_execute_with_temporal",
    )


@pytest.fixture
def alk_side_effects(monkeypatch):
    """No websocket notification for a started ALK execution."""
    monkeypatch.setattr(
        "simulate.services.alk_simulate_ingestion.notify_simulation_update",
        lambda **kwargs: None,
    )


# ---------------------------------------------------------------------------
# Execute endpoint: Temporal and hosted runner paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("outsider", OUTSIDE_RUN_SCOPE)
def test_execute_answers_not_found_for_agent_outside_run_scope(
    scope, execute_path, outsider
):
    agent = getattr(scope, outsider)

    response = _execute(scope, simulator_id=str(agent.id))

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    assert response.data["message"] == "Simulator agent not found"
    execute_path.start.assert_not_called()
    assert not _executions(scope).exists()


def test_execute_uses_requested_agent_in_run_scope(scope, execute_path):
    response = _execute(scope, simulator_id=str(scope.in_scope.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    execute_path.start.assert_called_once()
    started = execute_path.start.call_args.kwargs
    assert started["simulator_id"] == str(scope.in_scope.id)
    assert _executions(scope).get().simulator_agent_id == scope.in_scope.id


def test_execute_without_agent_uses_run_test_agent(scope, execute_path):
    response = _execute(scope)

    assert response.status_code == status.HTTP_200_OK, response.data
    execute_path.start.assert_called_once()
    assert execute_path.start.call_args.kwargs["simulator_id"] is None
    assert _executions(scope).get().simulator_agent_id == scope.own.id


@pytest.mark.parametrize("outsider", OUTSIDE_RUN_SCOPE)
def test_execute_method_uses_run_test_agent_for_agent_outside_run_scope(
    scope, execute_path, outsider
):
    """Called directly, past the endpoint's check, each execute path still uses
    only the run test's own agent and forwards no other id."""
    agent = getattr(scope, outsider)
    clear_workspace_context()

    result = getattr(RunTestExecutionView(), execute_path.method)(
        run_test=scope.run_test,
        scenario_ids=[str(scope.scenario.id)],
        simulator_id=str(agent.id),
    )

    assert result["success"] is True, result
    execution = SimTestExecution.no_workspace_objects.get(id=result["execution_id"])
    assert execution.simulator_agent_id == scope.own.id
    assert execute_path.start.call_args.kwargs["simulator_id"] is None


def test_default_workspace_run_uses_organization_wide_agent(
    scope, workspace, execute_path
):
    """A default workspace's scope also covers the organization's agents with
    no workspace."""
    RunTest.no_workspace_objects.filter(id=scope.run_test.id).update(
        workspace=workspace
    )
    # The run test's attached scenario moves with it: a run loads only
    # scenarios inside its run test's workspace scope.
    Scenarios.no_workspace_objects.filter(id=scope.scenario.id).update(
        workspace=workspace
    )
    agent = _organization_wide_agent(scope)

    response = _execute(scope, simulator_id=str(agent.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    assert execute_path.start.call_args.kwargs["simulator_id"] == str(agent.id)
    assert _executions(scope).get().simulator_agent_id == agent.id


def test_other_workspace_run_answers_not_found_for_organization_wide_agent(
    scope, execute_path
):
    """Any workspace but a default one covers only its own agents."""
    agent = _organization_wide_agent(scope)

    response = _execute(scope, simulator_id=str(agent.id))

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    assert response.data["message"] == "Simulator agent not found"
    execute_path.start.assert_not_called()
    assert not _executions(scope).exists()


# ---------------------------------------------------------------------------
# ALK start
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("outsider", OUTSIDE_RUN_SCOPE)
def test_alk_start_answers_missing_agent_for_agent_outside_run_scope(
    scope, alk_side_effects, outsider
):
    agent = getattr(scope, outsider)

    response = _alk_start(scope, simulator_agent_id=str(agent.id))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == f"Simulator agent {agent.id} not found"
    assert not _executions(scope).exists()


def test_alk_start_uses_requested_agent_in_run_scope(scope, alk_side_effects):
    response = _alk_start(scope, simulator_agent_id=str(scope.in_scope.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    execution = _executions(scope).get()
    assert str(execution.id) == response.data["result"]["test_execution_id"]
    assert execution.simulator_agent_id == scope.in_scope.id


# ---------------------------------------------------------------------------
# Test executor
# ---------------------------------------------------------------------------


def _start_executor_run(scope, monkeypatch, simulator_id):
    from simulate.services.test_executor import TestExecutor

    executor = TestExecutor(initialize_voice_service=False)
    # Only the execution record is under test here, not the calls.
    monkeypatch.setattr(executor, "_parse_dataset_scenario", lambda scenario: [])
    monkeypatch.setattr(
        executor,
        "_execute_scenario_with_calls",
        lambda *args, **kwargs: {"total_calls": 0},
    )
    # A worker runs with no request and no workspace bound.
    clear_workspace_context()
    result = executor.execute_test(
        run_test_id=str(scope.run_test.id),
        user_id=str(scope.user.id),
        scenario_ids=[str(scope.scenario.id)],
        simulator_id=simulator_id,
    )
    assert result["success"] is True, result
    return SimTestExecution.no_workspace_objects.get(id=result["execution_id"])


@pytest.mark.parametrize("outsider", OUTSIDE_RUN_SCOPE)
def test_executor_uses_run_test_agent_for_agent_outside_run_scope(
    scope, monkeypatch, outsider
):
    agent = getattr(scope, outsider)

    execution = _start_executor_run(scope, monkeypatch, str(agent.id))

    assert execution.simulator_agent_id != agent.id
    assert execution.simulator_agent_id == scope.own.id


def test_executor_uses_requested_agent_in_run_scope(scope, monkeypatch):
    execution = _start_executor_run(scope, monkeypatch, str(scope.in_scope.id))

    assert execution.simulator_agent_id == scope.in_scope.id


# ---------------------------------------------------------------------------
# Components PATCH
# ---------------------------------------------------------------------------


def test_components_patch_answers_not_found_for_agent_of_another_workspace(scope):
    response = _patch_components(scope, scope.other_workspace)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    assert response.data["message"] == "Simulator agent not found"
    scope.run_test.refresh_from_db()
    assert scope.run_test.simulator_agent_id == scope.own.id


def test_components_patch_assigns_agent_in_run_scope(scope):
    response = _patch_components(scope, scope.in_scope)

    assert response.status_code == status.HTTP_200_OK, response.data
    scope.run_test.refresh_from_db()
    assert scope.run_test.simulator_agent_id == scope.in_scope.id
