import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, HostedHarnessJob
from simulate.selectors.agent_environments import (
    environment_jobs,
    pending_composition_keys,
)
from simulate.services.agent_overview import annotate_agent_rows
from simulate.tests.test_agent_overview_api import (
    AGENTS,
    _agent,
    _environment,
    _names,
    _pinned_environment,
    _rows,
)
from simulate.tests.test_harness_environment_list_filters import _get, _payload, _set

State = HostedHarnessJob.State

pytestmark = pytest.mark.django_db


def _adapting(job, composition, *, reference=None):
    return _payload(
        _set(job, state=State.COMPLETED),
        metadata={
            "adaptation": {"mode": "run"},
            "adaptation_result": {"composition_id": reference or str(composition.id)},
        },
    )


def _unversioned(agent, minutes, kind="github"):
    job = _environment(agent, minutes, kind=kind)
    _set(job, run_test=None, agent_version=None)
    return _payload(job, metadata={"agent_definition_id": str(agent.id)})


@pytest.fixture
def mixed_agents(organization, workspace, user):
    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, created_by=user
    )
    agents = {
        name: _agent(organization, workspace, name, provider="")
        for name in (
            "Tested",
            "Pinned",
            "Unversioned",
            "Hidden",
            "Sibling",
            "Upper",
            "Reviewed",
            "Benchmark",
            "Idle",
        )
    }
    _environment(agents["Tested"], 1, kind="archive")
    _environment(agents["Tested"], 2, kind="github")
    _pinned_environment(agents["Pinned"], 3)
    _unversioned(agents["Unversioned"], 4)
    hidden = _environment(agents["Hidden"], 5, kind="archive")
    _adapting(_environment(agents["Tested"], 0, kind="archive"), hidden)
    shown = _environment(agents["Sibling"], 6, kind="github")
    _set(_adapting(_environment(agents["Idle"], 7), shown), workspace=sibling)
    upper = _environment(agents["Upper"], 8, kind="archive")
    _adapting(_environment(agents["Idle"], 9), upper, reference=str(upper.id).upper())
    _payload(
        _set(_environment(agents["Reviewed"], 10), state=State.COMPLETED),
        metadata={"adaptation": {"mode": "review"}},
    )
    _payload(
        _environment(agents["Benchmark"], 11),
        metadata={"benchmark_job": {"id": "b"}},
    )
    return agents


def _oracle(organization, workspace):
    return {
        agent.agent_name: agent
        for agent in annotate_agent_rows(
            AgentDefinition.objects.filter(organization=organization),
            workspace=workspace,
        )
    }


def test_environment_counts_match_the_correlated_reading(
    auth_client, organization, workspace, mixed_agents
):
    oracle = _oracle(organization, workspace)
    rows = _rows(auth_client)

    assert {name: rows[name]["environment_count"] for name in mixed_agents} == {
        name: oracle[name]._environment_count for name in mixed_agents
    }
    assert rows["Hidden"]["environment_count"] == 0
    assert rows["Tested"]["environment_count"] == 3
    assert rows["Sibling"]["environment_count"] == 1
    assert rows["Upper"]["environment_count"] == 1
    assert rows["Unversioned"]["environment_count"] == 1


def test_environments_filter_matches_the_correlated_reading(
    auth_client, organization, workspace, mixed_agents
):
    oracle = _oracle(organization, workspace)
    expected_with = sorted(
        name for name in mixed_agents if oracle[name]._in_environment
    )

    assert _names(auth_client, environments="with") == expected_with
    assert _names(auth_client, environments="without") == sorted(
        set(mixed_agents) - set(expected_with)
    )
    assert _names(auth_client, environments=["with", "without"]) == sorted(mixed_agents)
    assert "Hidden" not in expected_with
    assert {"Sibling", "Upper", "Unversioned", "Pinned"} <= set(expected_with)


@pytest.mark.parametrize("source", ["github", "archive"])
def test_source_filter_matches_the_correlated_reading(
    auth_client, organization, workspace, mixed_agents, source
):
    oracle = _oracle(organization, workspace)

    assert _names(auth_client, source=source) == sorted(
        name for name in mixed_agents if oracle[name]._source == source
    )


def test_source_filter_reads_the_first_listed_environment(
    auth_client, organization, workspace, mixed_agents
):
    assert "Tested" in _names(auth_client, source="archive")
    assert "Tested" not in _names(auth_client, source="github")
    assert "Hidden" not in _names(auth_client, source="archive")


def test_pending_composition_keys_keep_scope_and_skip_unparsed_ids(
    organization, workspace
):
    agent = _agent(organization, workspace, "Keys")
    composition = _environment(agent, 2)
    _adapting(_environment(agent, 1), composition)
    _adapting(_environment(agent, 3), composition, reference="not-a-uuid")
    _adapting(
        _environment(agent, 4), composition, reference=str(composition.id).upper()
    )

    keys = pending_composition_keys(environment_jobs())

    assert keys == {(organization.id, workspace.id, composition.id)}


def test_options_view_returns_only_id_and_name_without_hydrating(
    auth_client, organization, workspace
):
    first = _agent(organization, workspace, "Alpha")
    _agent(organization, workspace, "Beta")

    with patch("simulate.views.agent_definition.hydrate_agent_rows") as hydrate:
        response = auth_client.get(
            AGENTS, {"view": "options", "limit": 1, "search": "Alpha"}
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["count"] == 1
    assert body["results"] == [{"id": str(first.id), "agent_name": "Alpha"}]
    hydrate.assert_not_called()


def test_options_view_rejects_an_unknown_view(auth_client):
    response = auth_client.get(AGENTS, {"view": "everything"})

    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_environment_list_reports_the_unfiltered_listed_total(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Totals")
    _environment(agent, 1)
    _set(_environment(agent, 2), state=State.COMPLETED)
    hidden = _environment(agent, 3)
    _adapting(_environment(agent, 4), hidden)

    unfiltered = _get(auth_client, workspace)
    searched = _get(auth_client, workspace, search=uuid.uuid4().hex)
    completed = _get(auth_client, workspace, status="completed")

    assert unfiltered["listed_total"] == unfiltered["count"] == 3
    assert searched["count"] == 0
    assert searched["listed_total"] == 3
    assert completed["listed_total"] == 3
