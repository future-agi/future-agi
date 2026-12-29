"""Agents saved before agents kept a workspace are read from the organization's
default workspace only; an agent with a workspace still matches it exactly."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.run_test import RunTest
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
    CurrentDefinitionSource,
)
from tracer.services.dashboard_metrics_catalog import (
    resolve_property_catalog_agent_scope,
)

pytestmark = pytest.mark.django_db

SIMULATION_AGENTS = "/tracer/dashboard/simulation-agents/"
FILTER_VALUES = "/tracer/dashboard/filter_values/"
PASS_FAIL_VALUES = [
    {"value": "Passed", "label": "Passed"},
    {"value": "Failed", "label": "Failed"},
]


def _other_workspace(organization, user):
    return Workspace.objects.create(
        name="Other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _agent(organization, workspace, name="Scoped Agent"):
    agent = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567002",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    if workspace is None:
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(workspace=None)
        agent.refresh_from_db()
    return agent


def _eval_config(agent, organization, run_workspace):
    run_test = RunTest.objects.create(
        name="Scoped Run",
        agent_definition=agent,
        organization=organization,
        workspace=run_workspace,
    )
    template = EvalTemplate.objects.create(
        name=f"Scoped Eval {agent.id.hex[:8]}",
        organization=organization,
        workspace=run_workspace,
        config={"output": "pass_fail"},
    )
    return SimulateEvalConfig.objects.create(
        name="Scoped Eval Config",
        eval_template=template,
        run_test=run_test,
    )


def _eval_values(client, eval_config):
    response = client.get(
        FILTER_VALUES,
        {
            "source": "simulation",
            "metric_name": str(eval_config.id),
            "metric_type": "eval_metric",
            "page_size": 10,
        },
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]["values"]


def _agent_ids(client):
    response = client.get(SIMULATION_AGENTS)
    assert response.status_code == 200, response.content
    return {agent["id"] for agent in response.json()["result"]["agents"]}


def _catalog_scope(workspace, agent):
    return resolve_property_catalog_agent_scope(
        workspace, str(agent.id), deadline=ReadDeadline.start(10_000)
    )


def _simulation_config_ids(organization, workspace, agent):
    scope = {
        "organization_id": organization.id,
        "workspace_id": workspace.id,
        "project_ids": [],
        "agent_definition_id": str(agent.id),
    }
    source = CurrentDefinitionSource(ReadDeadline.start(10_000))
    with CaptureQueriesContext(connection) as queries:
        families = list(source._families(scope, {}))
    assert len(queries) == 0
    simulations = next(family[5] for family in families if family[2] == "simulation")
    return set(simulations.values_list("id", flat=True))


def test_definition_source_reads_an_agent_without_a_workspace_in_the_default_workspace(
    organization, workspace
):
    agent = _agent(organization, None)
    eval_config = _eval_config(agent, organization, workspace)

    assert _simulation_config_ids(organization, workspace, agent) == {eval_config.id}


def test_definition_source_skips_an_agent_without_a_workspace_in_another_workspace(
    organization, workspace, user
):
    other = _other_workspace(organization, user)
    agent = _agent(organization, None)
    _eval_config(agent, organization, other)

    assert _simulation_config_ids(organization, other, agent) == set()


def test_catalog_scope_accepts_an_agent_without_a_workspace_in_the_default_workspace(
    organization, workspace
):
    agent = _agent(organization, None)

    assert _catalog_scope(workspace, agent) == str(agent.id)


def test_catalog_scope_refuses_an_agent_without_a_workspace_in_another_workspace(
    organization, workspace, user
):
    agent = _agent(organization, None)

    with pytest.raises(ValueError, match="agent_definition_id is invalid"):
        _catalog_scope(_other_workspace(organization, user), agent)


def test_catalog_scope_accepts_an_agent_with_a_workspace_only_there(
    organization, workspace, user
):
    other = _other_workspace(organization, user)
    agent = _agent(organization, other)

    assert _catalog_scope(other, agent) == str(agent.id)
    with pytest.raises(ValueError, match="agent_definition_id is invalid"):
        _catalog_scope(workspace, agent)


def test_eval_filter_values_include_an_agent_without_a_workspace_in_the_default_workspace(
    auth_client, organization, workspace
):
    """A run in the default workspace of an agent saved without a workspace."""
    agent = _agent(organization, None)
    eval_config = _eval_config(agent, organization, workspace)

    assert _eval_values(auth_client, eval_config) == PASS_FAIL_VALUES


def test_eval_filter_values_skip_an_agent_without_a_workspace_in_another_workspace(
    auth_client, organization, workspace, user
):
    other = _other_workspace(organization, user)
    agent = _agent(organization, None)
    eval_config = _eval_config(agent, organization, other)
    auth_client.set_workspace(other)

    assert _eval_values(auth_client, eval_config) == []


def test_eval_filter_values_match_an_agent_with_a_workspace_only_there(
    auth_client, organization, workspace, user
):
    other = _other_workspace(organization, user)
    own = _eval_config(_agent(organization, workspace), organization, workspace)
    elsewhere = _eval_config(
        _agent(organization, other, name="Other Agent"), organization, workspace
    )

    assert _eval_values(auth_client, own) == PASS_FAIL_VALUES
    assert _eval_values(auth_client, elsewhere) == []


def test_simulation_agents_lists_an_agent_without_a_workspace_in_the_default_workspace(
    auth_client, organization, workspace
):
    agent = _agent(organization, None)

    assert str(agent.id) in _agent_ids(auth_client)


def test_simulation_agents_skips_an_agent_without_a_workspace_in_another_workspace(
    auth_client, organization, workspace, user
):
    agent = _agent(organization, None)
    auth_client.set_workspace(_other_workspace(organization, user))

    assert str(agent.id) not in _agent_ids(auth_client)


def test_simulation_agents_lists_an_agent_with_a_workspace_only_there(
    auth_client, organization, workspace, user
):
    other = _other_workspace(organization, user)
    agent = _agent(organization, other)

    assert str(agent.id) not in _agent_ids(auth_client)
    auth_client.set_workspace(other)
    assert str(agent.id) in _agent_ids(auth_client)
