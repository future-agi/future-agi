"""Pinning an agent in GET /simulate/agent-definitions/ must only reorder rows."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from simulate.models import AgentDefinition

URL = "/simulate/agent-definitions/"


@pytest.fixture
def four_agents(db, organization, workspace):
    """Return [A, B, C, P] ordered newest to oldest with distinct created_at."""
    now = timezone.now()
    agents = []
    for index, name in enumerate(["A", "B", "C", "P"]):
        agent = AgentDefinition.objects.create(
            agent_name=f"Pin agent {name}",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="pagination fixture",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        AgentDefinition.objects.filter(id=agent.id).update(
            created_at=now - timedelta(hours=index)
        )
        agents.append(agent)
    return agents


def _walk(client, query):
    """Follow `page` until the last page; return (pages of ids, counts)."""
    pages = []
    counts = []
    page = 1
    while True:
        response = client.get(f"{URL}?limit=2&page={page}{query}")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        pages.append([item["id"] for item in data["results"]])
        counts.append(data["count"])
        if data["next"] is None:
            return pages, counts
        page += 1
        assert page <= 5


@pytest.mark.integration
@pytest.mark.api
class TestPinnedAgentPagination:
    def test_pinned_pages_keep_every_agent(self, auth_client, four_agents):
        a, b, c, p = (str(agent.id) for agent in four_agents)

        pinned, pinned_counts = _walk(auth_client, f"&agent_definition_id={p}")
        plain, plain_counts = _walk(auth_client, "")

        assert plain == [[a, b], [c, p]]
        assert pinned == [[p, a], [b, c]]
        flat = [agent_id for page in pinned for agent_id in page]
        assert sorted(flat) == sorted([a, b, c, p])
        assert pinned_counts == plain_counts == [4, 4]

    def test_pin_outside_filters_is_ignored(self, auth_client, four_agents):
        a, _b, _c, p = (str(agent.id) for agent in four_agents)

        pages, counts = _walk(
            auth_client, f"&agent_definition_id={p}&search=Pin+agent+A"
        )

        assert pages == [[a]]
        assert counts == [1]
