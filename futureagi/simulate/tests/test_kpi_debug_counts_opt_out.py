"""Run KPI reads can opt out of finished-run debug-failure counts."""

from unittest.mock import MagicMock

import pytest

from simulate.models import AgentDefinition, RunTest
from simulate.models.test_execution import TestExecution as SimulationExecution
from simulate.views import run_test as run_test_views

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def finished_execution(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="KPI opt-out agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
    )
    run = RunTest.objects.create(
        organization=organization,
        workspace=workspace,
        name="KPI opt-out run",
        agent_definition=agent,
    )
    return SimulationExecution.objects.create(
        run_test=run,
        status=SimulationExecution.ExecutionStatus.COMPLETED,
    )


def test_kpis_include_debug_counts_by_default(
    auth_client, finished_execution, monkeypatch
):
    connected = MagicMock(return_value=18)
    failing = MagicMock(return_value=3)
    has_analysis = MagicMock(return_value=True)
    monkeypatch.setattr(run_test_views, "connected_call_count", connected)
    monkeypatch.setattr(run_test_views, "failing_call_count", failing)
    monkeypatch.setattr(
        run_test_views, "has_debug_failures_analysis", has_analysis
    )

    response = auth_client.get(
        f"/simulate/test-executions/{finished_execution.id}/kpis/"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["debug_failures_connected_calls"] == 18
    assert body["failing_calls"] == 3
    assert body["has_debug_failures_analysis"] is True
    connected.assert_called_once_with(finished_execution)
    failing.assert_called_once_with(finished_execution)
    has_analysis.assert_called_once_with(finished_execution)


@pytest.mark.parametrize("param_value", ["false", "0", "no", "FALSE"])
def test_kpis_opt_out_skips_debug_count_queries(
    auth_client, finished_execution, monkeypatch, param_value
):
    connected = MagicMock(return_value=18)
    failing = MagicMock(return_value=3)
    has_analysis = MagicMock(return_value=True)
    monkeypatch.setattr(run_test_views, "connected_call_count", connected)
    monkeypatch.setattr(run_test_views, "failing_call_count", failing)
    monkeypatch.setattr(
        run_test_views, "has_debug_failures_analysis", has_analysis
    )

    response = auth_client.get(
        f"/simulate/test-executions/{finished_execution.id}/kpis/",
        {"include_debug_counts": param_value},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["debug_failures_connected_calls"] is None
    assert body["failing_calls"] is None
    assert body["has_debug_failures_analysis"] is None
    assert "total_calls" in body
    assert "completed_calls" in body
    connected.assert_not_called()
    failing.assert_not_called()
    has_analysis.assert_not_called()
