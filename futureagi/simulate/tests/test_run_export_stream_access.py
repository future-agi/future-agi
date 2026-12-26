"""Simulation run exports stop streaming once the requester loses membership."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.tests._asgi_stream import asgi_bodies
from simulate.models import AgentDefinition, CallExecution, RunTest, TestExecution
from simulate.models.simulator_agent import SimulatorAgent
from simulate.views import run_results_v3

EXPORT_URL = "/simulate/v3/test-executions/{}/export/"


@pytest.fixture
def export_execution(db, organization, workspace, user):
    from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from simulate.models import Scenarios

    agent = AgentDefinition.objects.create(
        agent_name="Export Stream Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=False,
        description="export test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name="Export Sim",
        prompt="You are a simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Export DS",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="situation")
    scenario = Scenarios.objects.create(
        name="Export Scn",
        description="d",
        source="s",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name="Export RunTest",
        description="d",
        agent_definition=agent,
        simulator_agent=sim_agent,
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=2,
        total_calls=2,
        simulator_agent=sim_agent,
        agent_definition=agent,
    )
    for idx in range(2):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            phone_number=f"+1650555010{idx}",
        )
    return execution


@pytest.mark.django_db
def test_csv_export_stops_when_member_is_removed(
    auth_client, user, export_execution, settings
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    response = auth_client.post(
        EXPORT_URL.format(export_execution.id), {"format": "csv"}, format="json"
    )
    assert response.status_code == 200

    def remove_member():
        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            is_active=False
        )

    bodies = asgi_bodies(response, remove_member)
    assert len(bodies) == 1
    assert bodies[0].decode().startswith("call_id,")


@pytest.mark.django_db
def test_csv_export_completes_while_member_remains_active(
    auth_client, export_execution, settings
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    response = auth_client.post(
        EXPORT_URL.format(export_execution.id), {"format": "csv"}, format="json"
    )
    assert response.status_code == 200

    bodies = asgi_bodies(response, lambda: None)
    assert len(bodies) == 3
    assert bodies[0].decode().startswith("call_id,")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("export_format", "generator_name"),
    [
        ("rlds_jsonl", "rlds_jsonl_from_queryset"),
        ("sft_jsonl", "sft_jsonl_from_queryset"),
    ],
)
def test_jsonl_exports_stop_when_member_is_removed(
    auth_client, user, export_execution, settings, export_format, generator_name
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0

    def fake_lines(*_args, **_kwargs):
        yield '{"row": 1}\n'
        yield '{"row": 2}\n'
        yield '{"row": 3}\n'

    with (
        patch.object(run_results_v3, "has_step_trajectories", return_value=True),
        patch.object(run_results_v3, generator_name, side_effect=fake_lines),
    ):
        response = auth_client.post(
            EXPORT_URL.format(export_execution.id),
            {"format": export_format},
            format="json",
        )
    assert response.status_code == 200

    def remove_member():
        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            is_active=False
        )

    bodies = asgi_bodies(response, remove_member)
    assert bodies == [b'{"row": 1}\n']
