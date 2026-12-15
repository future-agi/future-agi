"""A run's KPIs carry when that run started.

The run header read "Run Start" from the run test's ``created_at``, the moment the test (for a hosted
environment, the environment itself) was made, so every later run of it showed that same old time. The
KPI now reports the execution's own start.
"""

from datetime import UTC, datetime, timedelta

import pytest

from simulate.models import AgentDefinition, RunTest
from simulate.models.test_execution import TestExecution as SimulationExecution

pytestmark = [pytest.mark.integration, pytest.mark.api]

MADE = datetime(2026, 12, 3, 16, 25, 16, tzinfo=UTC)
STARTED = datetime(2026, 12, 3, 16, 33, 19, tzinfo=UTC)


@pytest.fixture
def run(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Run start agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
    )
    run = RunTest.objects.create(
        organization=organization,
        workspace=workspace,
        name="Run start",
        agent_definition=agent,
    )
    RunTest.objects.filter(id=run.id).update(created_at=MADE)
    return run


def _kpis(auth_client, execution):
    response = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")
    assert response.status_code == 200
    return response.json()


def _parsed(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_a_run_reports_its_own_start_not_when_its_test_was_made(auth_client, run):
    execution = SimulationExecution.objects.create(
        run_test=run,
        status=SimulationExecution.ExecutionStatus.COMPLETED,
        started_at=STARTED,
    )

    assert _parsed(_kpis(auth_client, execution)["started_at"]) == STARTED


def test_two_runs_of_one_test_report_two_starts(auth_client, run):
    first = SimulationExecution.objects.create(
        run_test=run,
        status=SimulationExecution.ExecutionStatus.COMPLETED,
        started_at=STARTED,
    )
    later = STARTED + timedelta(days=7)
    second = SimulationExecution.objects.create(
        run_test=run,
        status=SimulationExecution.ExecutionStatus.COMPLETED,
        started_at=later,
    )

    assert _parsed(_kpis(auth_client, first)["started_at"]) == STARTED
    assert _parsed(_kpis(auth_client, second)["started_at"]) == later
