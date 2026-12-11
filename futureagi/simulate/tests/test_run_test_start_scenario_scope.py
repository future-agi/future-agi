"""PostgreSQL + HTTP integration tests for RunTest execute scenario scoping.

Covers ``POST /simulate/run-tests/<id>/execute/`` (authenticated via real
``/accounts/token/`` JWT), ``check_scenarios_incomplete``, the Temporal
``setup_test_execution`` and ``create_call_execution_records`` activities,
``build_start_runner_job``, and ``precreate_alk_sim_call_executions``.
All data here is synthetic.
"""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    DatasetSourceChoices,
    Row,
    SourceChoices,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.run_test import CreateCallExecution
from simulate.services.alk_simulate_ingestion import precreate_alk_sim_call_executions
from simulate.services.hosted_runner import (
    HostedRunnerBuildError,
    build_start_runner_job,
)
from simulate.temporal.activities.test_execution import (
    create_call_execution_records,
    setup_test_execution,
)
from simulate.temporal.types.activities import CreateCallRecordsInput, SetupTestInput
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.temporal.common.heartbeat import Heartbeater

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

ORG_A_PERSONA = {"name": "Synthetic Org A Persona"}
ORG_A_SITUATION = "Synthetic org A situation"
ORG_B_SENTINEL_PERSONA = {"name": "Sentinel Org B Private Persona"}
ORG_B_SENTINEL_SITUATION = "Sentinel org B confidential dataset situation"


def _make_dataset_with_row(
    organization: Organization,
    workspace: Workspace,
    user,
    *,
    name: str,
    persona: dict,
    situation: str,
) -> tuple[Dataset, Row]:
    dataset = Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    persona_col = Column.objects.create(
        dataset=dataset,
        name="persona",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    situation_col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(persona_col.id), str(situation_col.id)]
    dataset.save(update_fields=["column_order"])
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        column=persona_col,
        row=row,
        value=json.dumps(persona),
    )
    Cell.objects.create(dataset=dataset, column=situation_col, row=row, value=situation)
    return dataset, row


def _make_org_fixtures(
    user,
    *,
    org_name: str,
    ws_name: str,
    is_default: bool,
    persona: dict,
    situation: str,
    scenario_name: str,
):
    org = Organization.objects.create(name=org_name)
    ws = Workspace.no_workspace_objects.create(
        name=ws_name,
        organization=org,
        created_by=user,
        is_default=is_default,
        is_active=True,
    )
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=f"{org_name} Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+15550000001",
        inbound=True,
        organization=org,
        workspace=ws,
        languages=["en"],
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=agent,
        organization=org,
        workspace=ws,
        version_number=1,
        version_name="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
        configuration_snapshot={
            "agent_type": AgentDefinition.AgentTypeChoices.TEXT,
            "contact_number": "+15550000001",
            "inbound": True,
        },
    )
    sim_agent = SimulatorAgent.no_workspace_objects.create(
        name=f"{org_name} Simulator",
        prompt=f"Synthetic prompt for {org_name}",
        organization=org,
        workspace=ws,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
    )
    dataset, row = _make_dataset_with_row(
        org,
        ws,
        user,
        name=f"{org_name} Dataset",
        persona=persona,
        situation=situation,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=scenario_name,
        description=f"Synthetic description for {scenario_name}",
        source="synthetic",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org,
        workspace=ws,
        dataset=dataset,
        agent_definition=agent,
        simulator_agent=sim_agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.no_workspace_objects.create(
        name=f"{org_name} Run Test",
        agent_definition=agent,
        agent_version=version,
        simulator_agent=sim_agent,
        organization=org,
        workspace=ws,
    )
    run_test.scenarios.add(scenario)
    return {
        "org": org,
        "ws": ws,
        "agent": agent,
        "version": version,
        "sim_agent": sim_agent,
        "dataset": dataset,
        "row": row,
        "scenario": scenario,
        "run_test": run_test,
    }


def _configure_temporal_execute(monkeypatch):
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


def test_start_rejects_foreign_org_completed_scenario_and_creates_no_records(
    user, monkeypatch
):
    """Org A member sending Org B's completed scenario UUID to execute gets 400,
    no foreign details in the response, and zero TestExecution/CallExecution rows."""
    org_a = _make_org_fixtures(
        user,
        org_name="Execute Scope Org A",
        ws_name="Execute Scope WS A",
        is_default=False,
        persona=ORG_A_PERSONA,
        situation=ORG_A_SITUATION,
        scenario_name="Org A Attached Scenario",
    )
    org_b = _make_org_fixtures(
        user,
        org_name="Execute Scope Org B",
        ws_name="Execute Scope WS B",
        is_default=False,
        persona=ORG_B_SENTINEL_PERSONA,
        situation=ORG_B_SENTINEL_SITUATION,
        scenario_name="Org B Confidential Scenario",
    )
    _configure_temporal_execute(monkeypatch)
    client_a = _member_client(org_a["org"], org_a["ws"])
    url = f"/simulate/run-tests/{org_a['run_test'].id}/execute/"

    with patch(
        "simulate.temporal.client.start_test_execution_workflow",
        return_value="wf-should-not-start",
    ) as start_wf:
        for payload in (
            {"scenario_ids": [str(org_b["scenario"].id)]},
            {"scenario_ids": [str(org_a["scenario"].id), str(org_b["scenario"].id)]},
        ):
            response = client_a.post(url, payload, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            body = json.dumps(response.json(), default=str)
            assert "Org B Confidential Scenario" not in body
            assert ORG_B_SENTINEL_SITUATION not in body

        start_wf.assert_not_called()

    assert not TestExecution.no_workspace_objects.filter(
        run_test=org_a["run_test"]
    ).exists()
    assert not CallExecution.no_workspace_objects.filter(
        test_execution__run_test=org_a["run_test"]
    ).exists()


def test_start_rejects_unattached_sibling_ws_and_deleted_but_allows_attached(
    user, monkeypatch
):
    """Execute rejects unattached same-org scenarios, sibling-workspace scenarios,
    and soft-deleted scenarios, while dispatching cleanly for an attached scenario."""
    org_a = _make_org_fixtures(
        user,
        org_name="Execute WS Org A",
        ws_name="Execute WS Alpha",
        is_default=False,
        persona=ORG_A_PERSONA,
        situation=ORG_A_SITUATION,
        scenario_name="WS Alpha Attached Scenario",
    )
    unattached_same_ws = Scenarios.no_workspace_objects.create(
        name="WS Alpha Unattached Scenario",
        description="",
        source="synthetic",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org_a["org"],
        workspace=org_a["ws"],
        agent_definition=org_a["agent"],
        simulator_agent=org_a["sim_agent"],
        status=StatusType.COMPLETED.value,
    )
    sibling_ws = Workspace.no_workspace_objects.create(
        name="Execute WS Beta",
        organization=org_a["org"],
        created_by=user,
        is_default=False,
        is_active=True,
    )
    sibling_scenario = Scenarios.no_workspace_objects.create(
        name="WS Beta Sibling Scenario",
        description="",
        source="synthetic",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org_a["org"],
        workspace=sibling_ws,
        agent_definition=org_a["agent"],
        simulator_agent=org_a["sim_agent"],
        status=StatusType.COMPLETED.value,
    )
    # Even if a sibling-workspace scenario is linked via M2M, workspace scoping
    # on execute still prevents running it from WS Alpha.
    org_a["run_test"].scenarios.add(sibling_scenario)

    deleted_scenario = Scenarios.no_workspace_objects.create(
        name="WS Alpha Deleted Scenario",
        description="",
        source="synthetic",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org_a["org"],
        workspace=org_a["ws"],
        agent_definition=org_a["agent"],
        simulator_agent=org_a["sim_agent"],
        status=StatusType.COMPLETED.value,
    )
    org_a["run_test"].scenarios.add(deleted_scenario)
    deleted_scenario.deleted = True
    deleted_scenario.save(update_fields=["deleted"])

    _configure_temporal_execute(monkeypatch)
    client_a = _member_client(org_a["org"], org_a["ws"])
    url = f"/simulate/run-tests/{org_a['run_test'].id}/execute/"

    with patch(
        "simulate.temporal.client.start_test_execution_workflow",
        return_value="wf-org-a-1",
    ) as start_wf:
        for bad_id in (
            str(unattached_same_ws.id),
            str(sibling_scenario.id),
            str(deleted_scenario.id),
            str(uuid.uuid4()),
        ):
            resp = client_a.post(url, {"scenario_ids": [bad_id]}, format="json")
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        start_wf.assert_not_called()
        assert not TestExecution.no_workspace_objects.filter(
            run_test=org_a["run_test"]
        ).exists()

        # Positive control: own attached completed scenario succeeds.
        ok = client_a.post(
            url,
            {"scenario_ids": [str(org_a["scenario"].id)]},
            format="json",
        )
        assert ok.status_code == status.HTTP_200_OK, ok.content
        start_wf.assert_called_once()
        assert start_wf.call_args.kwargs["scenario_ids"] == [str(org_a["scenario"].id)]

    assert (
        TestExecution.no_workspace_objects.filter(run_test=org_a["run_test"]).count()
        == 1
    )


def test_start_view_rejects_foreign_scenario_even_when_completeness_gate_open(
    user, monkeypatch
):
    """Defense in depth in RunTestExecutionView: even if check_scenarios_incomplete
    returns None, the view itself refuses foreign or unattached scenario IDs."""
    org_a = _make_org_fixtures(
        user,
        org_name="View Gate Org A",
        ws_name="View Gate WS A",
        is_default=False,
        persona=ORG_A_PERSONA,
        situation=ORG_A_SITUATION,
        scenario_name="View Gate Org A Scenario",
    )
    org_b = _make_org_fixtures(
        user,
        org_name="View Gate Org B",
        ws_name="View Gate WS B",
        is_default=False,
        persona=ORG_B_SENTINEL_PERSONA,
        situation=ORG_B_SENTINEL_SITUATION,
        scenario_name="View Gate Org B Scenario",
    )
    _configure_temporal_execute(monkeypatch)
    client_a = _member_client(org_a["org"], org_a["ws"])
    url = f"/simulate/run-tests/{org_a['run_test'].id}/execute/"

    with (
        patch("simulate.views.run_test.check_scenarios_incomplete", return_value=None),
        patch(
            "simulate.temporal.client.start_test_execution_workflow",
            return_value="wf-should-not-start",
        ) as start_wf,
    ):
        response = client_a.post(
            url,
            {"scenario_ids": [str(org_b["scenario"].id)]},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    start_wf.assert_not_called()
    assert not TestExecution.no_workspace_objects.filter(
        run_test=org_a["run_test"]
    ).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_temporal_activities_exclude_foreign_org_scenarios_and_rows(user):
    """Direct calls to setup_test_execution and create_call_execution_records
    with no workspace context never load a foreign organization's scenario or
    dataset cells into the caller's execution records."""
    org_a = await sync_to_async(_make_org_fixtures)(
        user,
        org_name="Temporal Scope Org A",
        ws_name="Temporal Scope WS A",
        is_default=False,
        persona=ORG_A_PERSONA,
        situation=ORG_A_SITUATION,
        scenario_name="Temporal Org A Scenario",
    )
    org_b = await sync_to_async(_make_org_fixtures)(
        user,
        org_name="Temporal Scope Org B",
        ws_name="Temporal Scope WS B",
        is_default=False,
        persona=ORG_B_SENTINEL_PERSONA,
        situation=ORG_B_SENTINEL_SITUATION,
        scenario_name="Temporal Org B Scenario",
    )
    test_execution = await sync_to_async(TestExecution.no_workspace_objects.create)(
        run_test=org_a["run_test"],
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=2,
        scenario_ids=[str(org_b["scenario"].id), str(org_a["scenario"].id)],
        simulator_agent=org_a["sim_agent"],
        agent_definition=org_a["agent"],
        agent_version=org_a["version"],
    )

    # Simulate a Temporal worker process with no active workspace context.
    clear_workspace_context()

    with patch("temporalio.activity.info"):
        setup_out = await setup_test_execution(
            SetupTestInput(
                test_execution_id=str(test_execution.id),
                run_test_id=str(org_a["run_test"].id),
                scenario_ids=[str(org_b["scenario"].id), str(org_a["scenario"].id)],
            )
        )

    assert setup_out.success is True
    assert [s["id"] for s in setup_out.scenarios] == [str(org_a["scenario"].id)]
    assert setup_out.scenarios[0]["row_ids"] == [str(org_a["row"].id)]
    assert str(org_b["scenario"].id) not in json.dumps(setup_out.scenarios)
    assert str(org_b["row"].id) not in json.dumps(setup_out.scenarios)

    # Also test create_call_execution_records directly with:
    # 1. Org B's scenario + Org B's row (must be skipped completely), and
    # 2. Org A's scenario paired with Org B's row_id (must not read Org B cells).
    scenarios_payload = [
        {
            "id": str(org_b["scenario"].id),
            "name": org_b["scenario"].name,
            "dataset_id": str(org_b["dataset"].id),
            "row_ids": [str(org_b["row"].id)],
        },
        {
            "id": str(org_a["scenario"].id),
            "name": org_a["scenario"].name,
            "dataset_id": str(org_a["dataset"].id),
            "row_ids": [str(org_b["row"].id), str(org_a["row"].id)],
        },
    ]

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
        call_out = await create_call_execution_records(
            CreateCallRecordsInput(
                test_execution_id=str(test_execution.id),
                scenarios=scenarios_payload,
                simulator_agent={"id": str(org_a["sim_agent"].id)},
            )
        )

    assert call_out.error is None
    calls = await sync_to_async(list)(
        CallExecution.no_workspace_objects.filter(test_execution=test_execution)
    )
    assert len(calls) == 2
    assert all(call.scenario_id == org_a["scenario"].id for call in calls)
    assert not any(call.scenario_id == org_b["scenario"].id for call in calls)

    create_calls = await sync_to_async(list)(
        CreateCallExecution.no_workspace_objects.filter(
            call_execution__test_execution=test_execution
        )
    )
    serialized_calls = json.dumps(
        [call.call_metadata for call in calls]
        + [record.metadata for record in create_calls],
        default=str,
    )
    assert ORG_B_SENTINEL_PERSONA["name"] not in serialized_calls
    assert ORG_B_SENTINEL_SITUATION not in serialized_calls
    assert ORG_A_SITUATION in serialized_calls


def test_hosted_runner_and_alk_precreate_exclude_foreign_org_scenarios(user, settings):
    """build_start_runner_job and precreate_alk_sim_call_executions both scope
    scenario queries to run_test.organization and run_test.workspace."""
    settings.ALK_RUNNER_DEFAULT_CHAT_TARGET = "synthetic.runner:target"
    org_a = _make_org_fixtures(
        user,
        org_name="Hosted Scope Org A",
        ws_name="Hosted Scope WS A",
        is_default=False,
        persona=ORG_A_PERSONA,
        situation=ORG_A_SITUATION,
        scenario_name="Hosted Org A Scenario",
    )
    org_b = _make_org_fixtures(
        user,
        org_name="Hosted Scope Org B",
        ws_name="Hosted Scope WS B",
        is_default=False,
        persona=ORG_B_SENTINEL_PERSONA,
        situation=ORG_B_SENTINEL_SITUATION,
        scenario_name="Hosted Org B Scenario",
    )
    test_execution = TestExecution.no_workspace_objects.create(
        run_test=org_a["run_test"],
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        scenario_ids=[str(org_b["scenario"].id)],
        simulator_agent=org_a["sim_agent"],
        agent_definition=org_a["agent"],
        agent_version=org_a["version"],
    )

    clear_workspace_context()

    # Foreign-only scenario ID must raise instead of loading Org B's rows.
    with pytest.raises(HostedRunnerBuildError, match="no scenarios available"):
        build_start_runner_job(
            test_execution_id=str(test_execution.id),
            run_test_id=str(org_a["run_test"].id),
            scenario_ids=[str(org_b["scenario"].id)],
            mode="chat",
        )

    # Mixed list loads only Org A's scenario and never includes Org B's cells.
    job = build_start_runner_job(
        test_execution_id=str(test_execution.id),
        run_test_id=str(org_a["run_test"].id),
        scenario_ids=[str(org_b["scenario"].id), str(org_a["scenario"].id)],
        mode="chat",
    )
    serialized_dataset = json.dumps(job["spec"]["scenario"]["dataset"], default=str)
    assert ORG_A_PERSONA["name"] in serialized_dataset
    assert ORG_A_SITUATION in serialized_dataset
    assert ORG_B_SENTINEL_PERSONA["name"] not in serialized_dataset
    assert ORG_B_SENTINEL_SITUATION not in serialized_dataset

    # precreate_alk_sim_call_executions also ignores Org B's scenario ID.
    precreated_ids = precreate_alk_sim_call_executions(test_execution)
    assert precreated_ids == []
    assert not CallExecution.no_workspace_objects.filter(
        test_execution=test_execution
    ).exists()
