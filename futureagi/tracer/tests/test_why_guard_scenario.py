"""Which organizations a change's guard adds a Simulate scenario for: those
that can open one. An organization created since Simulate became
environments-only gets the dataset, never a link to a page it can't see."""

from __future__ import annotations

from datetime import timedelta

import pytest

from simulate.models import AgentDefinition, Scenarios
from tracer.views import why_actions

pytestmark = pytest.mark.django_db

NAME = "Guard · Prompt v2.4 · 1a2b3c4d"


@pytest.mark.parametrize("environments_only", [False, True])
def test_a_scenario_is_made_and_linked_only_where_it_can_be_opened(
    organization, workspace, observe_project, settings, environments_only
):
    cutoff = organization.created_at + timedelta(days=-1 if environments_only else 1)
    settings.RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF = cutoff
    agent = AgentDefinition.objects.create(
        agent_name="Support",
        description="Support agent",
        agent_type="text",
        inbound=True,
        organization=organization,
        workspace=observe_project.workspace,
        production_project=observe_project,
    )
    scenario = Scenarios.objects.create(
        name=NAME,
        source="Runs that failed",
        organization=organization,
        workspace=workspace,
    )
    found = why_actions._agent_for(observe_project)
    linked = why_actions._scenario_for(NAME, organization, workspace)
    if environments_only:
        assert found is None and linked is None
    else:
        assert found.pk == agent.pk and linked.pk == scenario.pk
