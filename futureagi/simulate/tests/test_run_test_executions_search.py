"""Unit tests for search filtering on RunTestExecutionsView."""

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, AgentVersion, RunTest, Scenarios
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.views.run_test import RunTestExecutionsView

pytestmark = pytest.mark.django_db


def test_run_test_executions_search_matches_agent_version_status_and_call_scenario():
    org = Organization.objects.create(name="Search Sim Org")
    ws = Workspace.no_workspace_objects.create(
        name="Default", organization=org, is_default=True, is_active=True
    )
    user = User.objects.create_user(
        email="sim-search@example.test",
        name="Sim Search",
        password="Sim-Search-123!",
        organization=org,
    )
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name="Billing Support Bot",
        inbound=False,
        organization=org,
        workspace=ws,
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=agent,
        version_number=7,
        version_name="v7",
        configuration_snapshot={},
        commit_message="test",
        organization=org,
        workspace=ws,
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Checkout Regression Suite",
        agent_definition=agent,
        organization=org,
        workspace=ws,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name="Refund Escalation Flow",
        source="manual",
        organization=org,
        workspace=ws,
    )
    exec_match = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        agent_definition=agent,
        agent_version=version,
        status=TestExecution.ExecutionStatus.COMPLETED,
        scenario_ids=[],
    )
    CallExecution.no_workspace_objects.create(
        test_execution=exec_match,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
    )
    other_id = "ab12cd34-9f8e-4d7c-8b6a-5e4f3d2c1b0a"
    exec_other = TestExecution.no_workspace_objects.create(
        id=other_id,
        run_test=run_test,
        status=TestExecution.ExecutionStatus.FAILED,
        scenario_ids=[],
    )

    factory = APIRequestFactory()
    view = RunTestExecutionsView.as_view()

    def _run_search(query):
        req = factory.get(
            f"/simulate/run-tests/{run_test.id}/executions/?search={query}"
        )
        force_authenticate(req, user=user)
        req.organization = org
        req.workspace = ws
        resp = view(req, run_test_id=run_test.id)
        assert resp.status_code == 200
        return {row["id"] for row in resp.data["results"]}

    assert _run_search("Billing Support") == {str(exec_match.id)}
    assert _run_search("v7") == {str(exec_match.id)}
    assert _run_search("Refund Escalation") == {str(exec_match.id)}
    assert _run_search("FAILED") == {str(exec_other.id)}
    assert _run_search("nonexistent-xyz-999") == set()

    # Every run here belongs to the simulation, so its name tells none apart.
    assert _run_search("Checkout Regression") == set()
    # A run is found by its id, not by a few characters that are in it.
    assert _run_search(other_id) == {other_id}
    assert _run_search("AB12CD34") == {other_id}
    assert _run_search("b12") == set()
    assert _run_search("ab12cd3") == set()
