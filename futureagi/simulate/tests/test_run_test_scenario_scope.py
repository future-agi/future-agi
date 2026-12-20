"""Starting a run test runs only its own scenarios.

The execute endpoints (run test and prompt simulation) start a run only for
scenarios attached to the run test: a request naming a scenario of another
organization, or one of the same organization that is not attached, is
answered 404 and starts nothing. The run test endpoint also refuses an
attached scenario outside the run test's workspace scope. Workers that load a
run's scenarios by id load only those of the run test's organization and,
where the run test has a workspace, inside that workspace's scope.

Requests run as an organization Owner whose request resolved no workspace,
and the worker loaders run with no workspace bound, as a Temporal worker does,
so no model manager narrows these lookups on their behalf.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from model_hub.models.choices import StatusType
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import (
    AgentDefinition,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    SimulatorAgent,
)
from simulate.models.run_test import CreateCallExecution
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.views.prompt_simulation import ExecutePromptSimulationView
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
def hosted_route(starts, monkeypatch):
    """Route the execute endpoint to the hosted runner, which pre-creates the
    run's call rows before its stubbed workflow start."""
    monkeypatch.setattr(
        "simulate.views.run_test.app_settings.HOSTED_RUNNER_ENABLED",
        True,
        raising=False,
    )
    return starts


@pytest.fixture
def workspace_run(scope, user):
    """A chat run test in a non-default workspace of the organization, with
    three attached scenarios: one in that workspace, one in the organization's
    default workspace and one saved with no workspace."""
    run_workspace = Workspace.objects.create(
        name=f"Synthetic run workspace {uuid.uuid4().hex[:8]}",
        organization=scope.org,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    run_test = RunTest.objects.create(
        name="Synthetic workspace run test",
        description="Synthetic workspace run test",
        agent_definition=scope.run_test.agent_definition,
        organization=scope.org,
        workspace=run_workspace,
    )
    in_scope = _scenario(scope.org, run_workspace, "Run workspace scenario")
    no_workspace = _scenario(scope.org, run_workspace, "No workspace scenario")
    Scenarios.no_workspace_objects.filter(id=no_workspace.id).update(workspace=None)
    run_test.scenarios.add(in_scope, scope.own_a, no_workspace)
    return SimpleNamespace(
        run_test=run_test,
        in_scope=in_scope,
        default_workspace=scope.own_a,
        no_workspace=no_workspace,
    )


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


def _post(view, path, scope, scenario_ids, **view_kwargs):
    """POST ``view`` as the organization Owner, on a request that resolved the
    organization and no workspace."""
    clear_workspace_context()
    request = APIRequestFactory().post(
        path,
        {"scenario_ids": [str(scenario_id) for scenario_id in scenario_ids]},
        format="json",
    )
    request.organization = scope.org
    request.workspace = None
    force_authenticate(request, user=scope.user)
    set_workspace_context(workspace=None, organization=scope.org, user=scope.user)
    try:
        return view.as_view()(request, **view_kwargs)
    finally:
        clear_workspace_context()


def _execute(scope, scenario_ids, run_test=None):
    run_test_id = (run_test or scope.run_test).id
    return _post(
        RunTestExecutionView,
        f"/simulate/run-tests/{run_test_id}/execute/",
        scope,
        scenario_ids,
        run_test_id=run_test_id,
    )


def _execution_count(run_test):
    return SimTestExecution.no_workspace_objects.filter(run_test=run_test).count()


def _call_count(run_test):
    return CallExecution.no_workspace_objects.filter(
        test_execution__run_test=run_test
    ).count()


def _assert_refused(response, run_test, starts):
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    assert response.data["message"] == NOT_ATTACHED
    starts.native.assert_not_called()
    starts.hosted.assert_not_called()
    assert _execution_count(run_test) == 0
    assert _call_count(run_test) == 0


def test_scenario_of_another_organization_is_not_found_and_nothing_starts(
    scope, starts
):
    response = _execute(scope, [scope.own_a.id, scope.other_org.id])

    _assert_refused(response, scope.run_test, starts)


def test_unattached_scenario_of_the_same_organization_is_refused(scope, starts):
    response = _execute(scope, [scope.own_a.id, scope.unattached.id])

    _assert_refused(response, scope.run_test, starts)


@pytest.mark.parametrize("outside", ["default_workspace", "no_workspace"])
def test_attached_scenario_outside_the_run_test_workspace_is_refused(
    scope, workspace_run, hosted_route, outside
):
    requested = [workspace_run.in_scope.id, getattr(workspace_run, outside).id]

    response = _execute(scope, requested, workspace_run.run_test)

    _assert_refused(response, workspace_run.run_test, hosted_route)


def test_scenario_in_the_run_test_workspace_starts_on_the_hosted_route(
    scope, workspace_run, hosted_route
):
    response = _execute(scope, [workspace_run.in_scope.id], workspace_run.run_test)

    assert response.status_code == status.HTTP_200_OK, response.data
    hosted_route.hosted.assert_called_once()
    calls = CallExecution.no_workspace_objects.filter(
        test_execution__run_test=workspace_run.run_test
    )
    call_scenarios = set(calls.values_list("scenario_id", flat=True))
    assert call_scenarios == {workspace_run.in_scope.id}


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


def _prompt_run(organization, workspace, *scenarios):
    """A prompt simulation in ``workspace`` with ``scenarios`` attached."""
    template = PromptTemplate.objects.create(
        name="Synthetic prompt",
        organization=organization,
        workspace=workspace,
    )
    version = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
        commit_message="Initial version",
    )
    run_test = RunTest.objects.create(
        name="Synthetic prompt simulation",
        source_type="prompt",
        prompt_template=template,
        prompt_version=version,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(*scenarios)
    return run_test


@pytest.fixture
def prompt_run(scope):
    """A prompt simulation of the organization with one attached scenario."""
    return _prompt_run(scope.org, scope.run_test.workspace, scope.own_a)


@pytest.fixture
def prompt_executor(monkeypatch):
    """The prompt simulation's executor, stubbed to report a started run."""
    executor_cls = MagicMock()
    executor_cls.return_value.execute_test.return_value = {
        "success": True,
        "execution_id": str(uuid.uuid4()),
        "run_test_id": str(uuid.uuid4()),
        "status": "pending",
        "total_scenarios": 1,
        "total_calls": 1,
    }
    monkeypatch.setattr("simulate.views.prompt_simulation.TestExecutor", executor_cls)
    return executor_cls


def _execute_prompt(scope, prompt_run, scenario_ids):
    template_id = prompt_run.prompt_template_id
    run_id = prompt_run.id
    return _post(
        ExecutePromptSimulationView,
        f"/simulate/prompt-templates/{template_id}/simulations/{run_id}/execute/",
        scope,
        scenario_ids,
        prompt_template_id=template_id,
        run_test_id=run_id,
    )


def _assert_prompt_refused(response, prompt_run, prompt_executor):
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
    assert response.data["message"] == NOT_ATTACHED
    prompt_executor.assert_not_called()
    assert _execution_count(prompt_run) == 0


def test_prompt_simulation_refuses_scenario_of_another_organization(
    scope, prompt_run, prompt_executor
):
    requested = [scope.own_a.id, scope.other_org.id]

    response = _execute_prompt(scope, prompt_run, requested)

    _assert_prompt_refused(response, prompt_run, prompt_executor)


def test_prompt_simulation_refuses_unattached_scenario_of_the_same_organization(
    scope, prompt_run, prompt_executor
):
    requested = [scope.own_a.id, scope.unattached.id]

    response = _execute_prompt(scope, prompt_run, requested)

    _assert_prompt_refused(response, prompt_run, prompt_executor)


@pytest.mark.parametrize("outside", ["default_workspace", "no_workspace"])
def test_prompt_simulation_refuses_attached_scenario_outside_its_workspace(
    scope, workspace_run, prompt_executor, outside
):
    outside_scenario = getattr(workspace_run, outside)
    prompt_run = _prompt_run(
        scope.org,
        workspace_run.run_test.workspace,
        workspace_run.in_scope,
        outside_scenario,
    )
    requested = [workspace_run.in_scope.id, outside_scenario.id]

    response = _execute_prompt(scope, prompt_run, requested)

    _assert_prompt_refused(response, prompt_run, prompt_executor)


def test_prompt_simulation_starts_attached_scenarios(
    scope, prompt_run, prompt_executor
):
    response = _execute_prompt(scope, prompt_run, [scope.own_a.id])

    assert response.status_code == status.HTTP_200_OK, response.data
    execute_test = prompt_executor.return_value.execute_test
    execute_test.assert_called_once()
    assert execute_test.call_args.kwargs["scenario_ids"] == [str(scope.own_a.id)]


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
@pytest.mark.parametrize("other_org_first", [False, True])
async def test_call_records_activity_builds_no_call_for_another_organization(
    scope, execution, other_org_first
):
    from simulate.temporal.activities.test_execution import (
        create_call_execution_records,
    )
    from simulate.temporal.types.activities import CreateCallRecordsInput
    from tfc.temporal.common.heartbeat import Heartbeater

    ordered = [scope.own_a, scope.other_org]
    if other_org_first:
        ordered.reverse()
    scenarios = [{"id": str(scenario.id), "row_ids": []} for scenario in ordered]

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
        result = await create_call_execution_records(
            CreateCallRecordsInput(
                test_execution_id=str(execution.id),
                scenarios=scenarios,
            )
        )

    # A scenario outside the run's scope is treated as a missing one: the
    # activity stops at it and reports an error.
    assert result.error is not None
    assert "does not exist" in result.error
    calls = CallExecution.no_workspace_objects.filter(test_execution=execution)
    call_scenarios = await sync_to_async(list)(
        calls.values_list("scenario_id", flat=True)
    )
    expected = set() if other_org_first else {scope.own_a.id}
    assert set(call_scenarios) == expected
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


def test_hosted_call_rows_are_precreated_only_for_scenarios_in_scope(scope, execution):
    from simulate.services.alk_simulate_ingestion import (
        precreate_alk_sim_call_executions,
    )

    # Pre-created with no workspace bound, as for an Owner whose request has none.
    clear_workspace_context()
    precreate_alk_sim_call_executions(execution)

    calls = CallExecution.no_workspace_objects.filter(test_execution=execution)
    call_scenarios = set(calls.values_list("scenario_id", flat=True))
    assert call_scenarios == {scope.own_a.id}


@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_eval_mismatch_message_names_no_scenario_of_another_organization(
    scope, execution
):
    from simulate.temporal.activities import xl

    # A mapping value that is no column of the run's scenarios, so the
    # evaluation reports a mismatch naming the run's scenarios.
    mapping = {"input": str(uuid.uuid4())}
    eval_config = SimpleNamespace(
        id="synthetic-eval",
        name="Synthetic evaluation",
        eval_template=SimpleNamespace(config={}, output_type_normalized="score"),
        mapping=mapping,
        config={},
        save=MagicMock(),
    )
    call = SimpleNamespace(
        id="synthetic-call",
        test_execution=execution,
        agent_version=None,
        call_metadata={},
        eval_outputs={},
        save=MagicMock(),
    )

    # Evaluations run in a worker, with no workspace bound.
    clear_workspace_context()
    with (
        patch.object(xl, "effective_simulation_mapping", return_value=mapping),
        patch.object(xl, "build_simulation_context_map", return_value=({}, {})),
        pytest.raises(EvalConfigError) as raised,
    ):
        xl._run_single_evaluation(eval_config, call, {})

    assert scope.own_a.name in str(raised.value)
    assert scope.other_org.name not in str(raised.value)


@pytest.fixture
def plan_limit(monkeypatch):
    """The organization's free allowance is used up; records each rail checked."""
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering

    checked = []

    def refuse(org_id, event_type, *args, **kwargs):
        checked.append(event_type)
        return CheckResult(
            allowed=False,
            error_code="FREE_TIER_LIMIT",
            dimension="text_sim_tokens",
            reason="Free plan limit reached",
            current_usage=1_000_000,
            limit=1_000_000,
        )

    monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: False)
    monkeypatch.setattr(metering, "check_usage", refuse)
    return checked


def _assert_plan_limit(response):
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, response.data
    assert response.data["error_code"] == "FREE_TIER_LIMIT"
    assert response.data["dimension"] == "text_sim_tokens"


@pytest.mark.requires_ee
def test_execute_at_the_plan_limit_starts_nothing_on_the_hosted_route(
    scope, hosted_route, plan_limit
):
    response = _execute(scope, [scope.own_a.id])

    _assert_plan_limit(response)
    assert plan_limit == ["text_call"]
    hosted_route.hosted.assert_not_called()
    hosted_route.native.assert_not_called()
    assert _execution_count(scope.run_test) == 0
    assert _call_count(scope.run_test) == 0


@pytest.mark.requires_ee
def test_execute_of_a_repository_run_checks_the_saved_job_s_rail(
    scope, starts, plan_limit, monkeypatch
):
    execution = SimTestExecution.objects.create(
        run_test=scope.run_test,
        status=SimTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        scenario_ids=[str(scope.own_a.id)],
        agent_definition=scope.run_test.agent_definition,
    )
    job_id = uuid.uuid4()
    HostedHarnessJob.no_workspace_objects.create(
        id=job_id,
        organization=scope.org,
        workspace=scope.run_test.workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"execute-{job_id}",
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=scope.run_test,
        test_execution=execution,
    )
    rails = []
    # The saved contract says voice although the registered agent is TEXT.
    monkeypatch.setattr(
        "simulate.services.hosted_harness._resolve_scenario_modality",
        lambda job, scenario: rails.append(job.id) or "voice",
    )
    dispatch = MagicMock()
    monkeypatch.setattr(
        "simulate.views.run_test._dispatch_repository_harness_rerun", dispatch
    )

    response = _execute(scope, [scope.own_a.id])

    _assert_plan_limit(response)
    assert rails == [job_id]
    assert plan_limit == ["voice_call"]
    dispatch.assert_not_called()
    assert _execution_count(scope.run_test) == 1


@pytest.mark.requires_ee
def test_prompt_simulation_at_the_plan_limit_starts_nothing(
    scope, prompt_run, prompt_executor, plan_limit
):
    response = _execute_prompt(scope, prompt_run, [scope.own_a.id])

    _assert_plan_limit(response)
    assert plan_limit == ["text_call"]
    prompt_executor.return_value.execute_test.assert_not_called()
    assert _execution_count(prompt_run) == 0
