"""
Bulk deleting test executions soft-deletes them, like the single delete.

A queryset delete would cascade away call executions and everything hanging off
them (log entries, receipts, investigations), so the rows must stay.
"""

import pytest
from django.utils import timezone
from rest_framework import status

from simulate.models import AgentDefinition, Scenarios
from simulate.models.call_log_entry import CallLogEntry
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution

URL_TEMPLATE = "/simulate/run-tests/{}/delete-test-executions/"


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Bulk Delete Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Agent for bulk delete tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Bulk Delete Simulator",
        prompt="You are a test simulator agent.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, simulator_agent):
    return RunTest.objects.create(
        name="Bulk Delete Run",
        description="Run for bulk delete tests",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, workspace):
    return Scenarios.objects.create(
        name="Bulk Delete Scenario",
        source="Test source",
        organization=organization,
        workspace=workspace,
    )


def _execution(run_test, simulator_agent, agent_definition):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )


def _call_with_log(execution, scenario):
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.COMPLETED,
    )
    log = CallLogEntry.objects.create(
        call_execution=call,
        logged_at=timezone.now(),
        level=30,
        body="kept",
        payload={},
    )
    return call, log


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("select_all", [True, False], ids=["select-all", "by-ids"])
def test_bulk_delete_soft_deletes_runs_and_keeps_their_children(
    auth_client, run_test, simulator_agent, agent_definition, scenario, select_all
):
    execution = _execution(run_test, simulator_agent, agent_definition)
    call, log = _call_with_log(execution, scenario)
    payload = (
        {"select_all": True}
        if select_all
        else {"test_execution_ids": [str(execution.id)]}
    )

    response = auth_client.post(
        URL_TEMPLATE.format(run_test.id), payload, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["deleted_ids"] == [str(execution.id)]
    # Hidden from the default managers, but the rows are still there.
    assert not TestExecution.objects.filter(id=execution.id).exists()
    kept_execution = TestExecution.all_objects.get(id=execution.id)
    assert kept_execution.deleted is True
    assert kept_execution.deleted_at is not None
    kept_call = CallExecution.all_objects.get(id=call.id)
    assert kept_call.deleted is True
    assert kept_call.deleted_at is not None
    assert CallLogEntry.all_objects.filter(id=log.id).exists()


@pytest.mark.integration
@pytest.mark.api
def test_bulk_delete_leaves_unselected_runs_untouched(
    auth_client, run_test, simulator_agent, agent_definition, scenario
):
    gone = _execution(run_test, simulator_agent, agent_definition)
    stays = _execution(run_test, simulator_agent, agent_definition)
    _call_with_log(gone, scenario)
    stays_call, _ = _call_with_log(stays, scenario)

    response = auth_client.post(
        URL_TEMPLATE.format(run_test.id),
        {"test_execution_ids": [str(gone.id)]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert TestExecution.objects.filter(id=stays.id).exists()
    assert CallExecution.objects.filter(id=stays_call.id).exists()
