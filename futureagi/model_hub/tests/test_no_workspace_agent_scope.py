"""Agents saved before agents kept a workspace are read from the organization's
default workspace only; an agent with a workspace still matches it exactly."""

import pytest

from accounts.models.workspace import Workspace
from model_hub.services.bulk_selection import resolve_filtered_call_execution_ids
from model_hub.views.ai_filter import (
    SmartFilterGroundingError,
    _resolve_simulation_scope,
)
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution, TestExecution

pytestmark = pytest.mark.django_db


def _other_workspace(organization, user):
    return Workspace.objects.create(
        name="Other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _agent(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="ce-agent",
        inbound=True,
        description="fixture agent",
        organization=organization,
        workspace=workspace,
    )
    if workspace is None:
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(workspace=None)
        agent.refresh_from_db()
    return agent


def _calls(organization, workspace, count=3):
    """Calls of one agent whose agent, run and scenario all sit in ``workspace``."""
    agent = _agent(organization, workspace)
    run_test = RunTest.objects.create(
        name="ce-run-test", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="ce-scenario",
        source="test source",
        organization=organization,
        workspace=workspace,
    )
    if workspace is None:
        RunTest.no_workspace_objects.filter(pk=run_test.pk).update(workspace=None)
        Scenarios.no_workspace_objects.filter(pk=scenario.pk).update(workspace=None)
    execution = TestExecution.objects.create(run_test=run_test, agent_definition=agent)
    calls = [
        CallExecution.objects.create(test_execution=execution, scenario=scenario)
        for _ in range(count)
    ]
    return agent, calls


def _resolved(agent, organization, workspace):
    return resolve_filtered_call_execution_ids(
        project_id=agent.id,
        filters=[],
        organization=organization,
        workspace=workspace,
    )


def test_calls_of_an_agent_without_a_workspace_resolve_from_the_default_workspace(
    organization, workspace
):
    agent, calls = _calls(organization, None)
    assert agent.workspace_id is None

    result = _resolved(agent, organization, workspace)

    assert result.total_matching == len(calls)
    assert set(result.ids) == {call.id for call in calls}


def test_calls_of_an_agent_without_a_workspace_stay_hidden_from_another_workspace(
    organization, workspace, user
):
    agent, _ = _calls(organization, None)

    result = _resolved(agent, organization, _other_workspace(organization, user))

    assert result.total_matching == 0
    assert result.ids == []


def test_calls_of_an_agent_with_a_workspace_resolve_only_there(
    organization, workspace, user
):
    other = _other_workspace(organization, user)
    agent, calls = _calls(organization, other)

    assert {*_resolved(agent, organization, other).ids} == {c.id for c in calls}
    assert _resolved(agent, organization, workspace).total_matching == 0


def test_ai_filter_grounds_an_agent_without_a_workspace_in_the_default_workspace(
    organization, workspace
):
    agent = _agent(organization, None)

    scope = _resolve_simulation_scope(workspace, agent_definition_id=agent.id)

    assert scope["agent_definition_id"] == str(agent.id)
    assert scope["workspace_id"] == str(workspace.id)


def test_ai_filter_refuses_an_agent_without_a_workspace_in_another_workspace(
    organization, workspace, user
):
    agent = _agent(organization, None)

    with pytest.raises(SmartFilterGroundingError):
        _resolve_simulation_scope(
            _other_workspace(organization, user), agent_definition_id=agent.id
        )


def test_ai_filter_grounds_an_agent_with_a_workspace_only_there(
    organization, workspace, user
):
    other = _other_workspace(organization, user)
    agent = _agent(organization, other)

    scope = _resolve_simulation_scope(other, agent_definition_id=agent.id)

    assert scope["agent_definition_id"] == str(agent.id)
    with pytest.raises(SmartFilterGroundingError):
        _resolve_simulation_scope(workspace, agent_definition_id=agent.id)
