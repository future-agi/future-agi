"""Starting a run test runs only its own scenarios.

The execute endpoint starts a run only for scenarios attached to the run test:
a request naming a scenario of another organization, or one of the same
organization that is not attached, is answered 404 and starts nothing.
Workers that load a run's scenarios by id load only those of the run test's
organization and, where the run test has a workspace, inside that workspace's
scope.

Requests run as an organization Owner whose request resolved no workspace,
and the worker loaders run with no workspace bound, as a Temporal worker does,
so no model manager narrows these lookups on their behalf.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, RunTest, Scenarios, SimulatorAgent
from simulate.models.run_test import CreateCallExecution
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.views.run_test import RunTestExecutionView
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

NOT_ATTACHED = "One or more selected scenarios are not attached to this run test."
OTHER_ORG_PROMPT = "Synthetic simulator prompt of another organization"


def _scenario(organization, workspace, name, simulator_agent=None):
    return Scenarios.objects.create(
        name=name,
        description=f"{name} situation",
        source="synthetic",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def scope(organization, workspace, user):
    """A chat run test with two attached scenarios, a scenario of the same
    organization that is not attached, one in another workspace of the same
    organization, and one of another organization."""
    agent = AgentDefinition.objects.create(
        agent_name="Synthetic chat agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="",
        inbound=True,
        description="Synthetic chat agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    run_test = RunTest.objects.create(
        name="Synthetic run test",
        description="Synthetic run test",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    own_a = _scenario(organization, workspace, "Own scenario A")
    own_b = _scenario(organization, workspace, "Own scenario B")
    run_test.scenarios.add(own_a, own_b)

    second_workspace = Workspace.objects.create(
        name=f"Synthetic second workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    org_b = Organization.objects.create(
        name=f"Synthetic other organization {uuid.uuid4().hex[:8]}"
    )
    workspace_b = Workspace.objects.create(
        name=f"Synthetic other workspace {uuid.uuid4().hex[:8]}",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    simulator_b = SimulatorAgent.objects.create(
        name="Synthetic simulator of another organization",
        prompt=OTHER_ORG_PROMPT,
        voice_provider="livekit",
        voice_name="synthetic-voice",
        model="gpt-4o",
        initial_message="Hi!",
        organization=org_b,
        workspace=workspace_b,
    )
    return SimpleNamespace(
        org=organization,
        user=user,
        run_test=run_test,
        own_a=own_a,
        own_b=own_b,
        unattached=_scenario(organization, workspace, "Unattached scenario"),
        second_workspace=_scenario(
            organization, second_workspace, "Second workspace scenario"
        ),
        other_org=_scenario(
            org_b, workspace_b, "Other organization scenario", simulator_b
        ),
    )


@pytest.fixture
def starts(monkeypatch):
    """Route the execute endpoint to the Temporal path, with both workflow
    starts stubbed."""
    monkeypatch.setattr(
        "simulate.views.run_test.app_settings.HOSTED_RUNNER_ENABLED",
        False,
        raising=False,
    )
    monkeypatch.setattr(
        "simulate.views.run_test.app_settings.TEMPORAL_TEST_EXECUTION_ENABLED",
        True,
        raising=False,
    )
    native = MagicMock(return_value="wf-scenario-scope")
    hosted = MagicMock(return_value="wf-scenario-scope-hosted")
    monkeypatch.setattr(
        "simulate.temporal.client.start_test_execution_workflow", native
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_simulation_runner_workflow", hosted
    )
    return SimpleNamespace(native=native, hosted=hosted)


@pytest.fixture
def execution(scope):
    """An execution of the run test naming an attached scenario and one of
    another organization."""
    return SimTestExecution.objects.create(
        run_test=scope.run_test,
        status=SimTestExecution.ExecutionStatus.PENDING,
        total_scenarios=2,
        scenario_ids=[str(scope.own_a.id), str(scope.other_org.id)],
        picked_up_by_executor=False,
        agent_definition=scope.run_test.agent_definition,
    )


def _execute(scope, scenario_ids):
    """POST the execute endpoint as the organization Owner, on a request that
    resolved the organization and no workspace."""
    clear_workspace_context()
    request = APIRequestFactory().post(
        f"/simulate/run-tests/{scope.run_test.id}/execute/",
        {"scenario_ids": [str(scenario_id) for scenario_id in scenario_ids]},
        format="json",
    )
    request.organization = scope.org
    request.workspace = None
    force_authenticate(request, user=scope.user)
    set_workspace_context(workspace=None, organization=scope.org, user=scope.user)
    try:
        return RunTestExecutionView.as_view()(request, run_test_id=scope.run_test.id)
    finally:
        clear_workspace_context()


def _execution_count(run_test):
    return SimTestExecution.no_workspace_objects.filter(run_test=run_test).count()


def _assert_refused(response, scope, starts):
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    assert response.data["message"] == NOT_ATTACHED
    starts.native.assert_not_called()
    starts.hosted.assert_not_called()
    assert _execution_count(scope.run_test) == 0


def test_scenario_of_another_organization_is_not_found_and_nothing_starts(
    scope, starts
):
    response = _execute(scope, [scope.own_a.id, scope.other_org.id])

    _assert_refused(response, scope, starts)


def test_unattached_scenario_of_the_same_organization_is_refused(scope, starts):
    response = _execute(scope, [scope.own_a.id, scope.unattached.id])

    _assert_refused(response, scope, starts)


def test_attached_scenarios_start_with_exactly_those_ids(scope, starts):
    expected = [str(scope.own_a.id), str(scope.own_b.id)]

    response = _execute(scope, [scope.own_a.id, scope.own_b.id])

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["scenario_ids"] == expected
    starts.native.assert_called_once()
    started = starts.native.call_args.kwargs["scenario_ids"]
    assert [str(scenario_id) for scenario_id in started] == expected
    starts.hosted.assert_not_called()
    execution = SimTestExecution.no_workspace_objects.get(run_test=scope.run_test)
    assert execution.scenario_ids == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_setup_activity_loads_no_scenario_of_another_organization(
    scope, execution
):
    from simulate.temporal.activities.test_execution import setup_test_execution
    from simulate.temporal.types.activities import SetupTestInput

    # A Temporal worker runs with no workspace bound.
    clear_workspace_context()
    with patch("temporalio.activity.info"):
        result = await setup_test_execution(
            SetupTestInput(
                test_execution_id=str(execution.id),
                run_test_id=str(scope.run_test.id),
                scenario_ids=[str(scope.own_a.id), str(scope.other_org.id)],
            )
        )

    assert result.success is True, result.error
    assert [loaded["id"] for loaded in result.scenarios] == [str(scope.own_a.id)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_call_records_activity_builds_no_call_for_another_organization(
    scope, execution
):
    from simulate.temporal.activities.test_execution import (
        create_call_execution_records,
    )
    from simulate.temporal.types.activities import CreateCallRecordsInput
    from tfc.temporal.common.heartbeat import Heartbeater

    # A Temporal worker runs with no workspace bound.
    clear_workspace_context()
    with (
        patch("temporalio.activity.info"),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch(
            "simulate.temporal.activities.test_execution._build_voice_settings",
            return_value={},
        ),
    ):
        await create_call_execution_records(
            CreateCallRecordsInput(
                test_execution_id=str(execution.id),
                scenarios=[
                    {"id": str(scope.own_a.id), "row_ids": []},
                    {"id": str(scope.other_org.id), "row_ids": []},
                ],
            )
        )

    calls = CallExecution.no_workspace_objects.filter(test_execution=execution)
    call_scenarios = await sync_to_async(list)(
        calls.values_list("scenario_id", flat=True)
    )
    assert set(call_scenarios) == {scope.own_a.id}
    other_prompts = await sync_to_async(
        CreateCallExecution.objects.filter(
            call_execution__test_execution=execution,
            system_prompt=OTHER_ORG_PROMPT,
        ).count
    )()
    assert other_prompts == 0


def _runner_job(scope, execution, scenario_ids):
    from simulate.services.hosted_runner import build_start_runner_job

    # The hosted runner builds its job in a worker, with no workspace bound.
    clear_workspace_context()
    with override_settings(
        ALK_RUNNER_DEFAULT_CHAT_TARGET="my_module:reply",
        ALK_RUNNER_API_URL="http://localhost:8000",
    ):
        return build_start_runner_job(
            test_execution_id=str(execution.id),
            run_test_id=str(scope.run_test.id),
            scenario_ids=[str(scenario_id) for scenario_id in scenario_ids],
            mode="chat",
        )


def test_hosted_runner_job_carries_no_scenario_of_another_organization(
    scope, execution
):
    job = _runner_job(scope, execution, [scope.own_a.id, scope.other_org.id])

    cases = job["spec"]["scenario"]["dataset"]
    assert [case["persona"]["name"] for case in cases] == [scope.own_a.name]


def test_hosted_runner_job_carries_no_scenario_of_another_workspace(scope, execution):
    job = _runner_job(scope, execution, [scope.own_a.id, scope.second_workspace.id])

    cases = job["spec"]["scenario"]["dataset"]
    assert [case["persona"]["name"] for case in cases] == [scope.own_a.name]
