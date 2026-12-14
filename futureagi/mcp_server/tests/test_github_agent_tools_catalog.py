import pytest

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services import github_app
from integrations.services.credentials import CredentialManager
from integrations.services.source_hosts import Branch, Repository, RepositoryPage
from integrations.views import github as github_views
from mcp_server.generated_registry import GeneratedToolRegistry
from simulate.models import AgentDefinition, AgentVersion

TOOLS = {
    "archive_agent",
    "list_integration_connections",
    "list_source_repositories",
    "list_source_branches",
}


@pytest.fixture
def github_connection(organization, workspace, user):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.GITHUB,
        display_name="acme",
        host_url=github_app.HOST_URL,
        encrypted_credentials=CredentialManager.encrypt({"installation_id": "42"}),
        external_project_name="42",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )


class FakeHost:
    def __init__(self):
        self.calls = []

    def list_repositories(self, connection, *, query, page):
        self.calls.append(("repositories", connection.id, query, page))
        return RepositoryPage(
            repositories=[Repository(7, "acme/agents", "main", True)],
            next_page=None,
        )

    def list_branches(self, connection, *, repository_id):
        self.calls.append(("branches", connection.id, repository_id))
        return [Branch("main", True), Branch("dev", False)]


def _call(auth_client, tool_name, params):
    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": tool_name, "params": params},
        format="json",
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]["data"]


def test_tools_are_in_the_simulation_group():
    registry = GeneratedToolRegistry.from_manifest()

    assert TOOLS <= {tool.name for tool in registry.list_by_groups(["simulation"])}
    assert registry.get("archive_agent").annotations["destructiveHint"] is True
    for name in ("list_source_repositories", "list_source_branches"):
        assert registry.get(name).annotations["openWorldHint"] is True


@pytest.mark.django_db
def test_archive_agent_soft_deletes_the_agent_and_its_versions(
    auth_client, organization, workspace
):
    agent = AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    AgentVersion.objects.create(
        agent_definition=agent,
        version_number=1,
        commit_message="v1",
        organization=organization,
        workspace=workspace,
    )

    _call(auth_client, "archive_agent", {"agent_id": str(agent.id)})

    agent.refresh_from_db()
    assert agent.deleted is True
    assert not AgentVersion.objects.filter(
        agent_definition=agent, deleted=False
    ).exists()


@pytest.mark.django_db
def test_list_integration_connections_returns_the_github_connection(
    auth_client, github_connection
):
    data = _call(auth_client, "list_integration_connections", {"platform": "github"})

    assert [row["id"] for row in data["connections"]] == [str(github_connection.id)]


@pytest.mark.django_db
def test_list_source_repositories_reaches_the_host(
    auth_client, github_connection, monkeypatch
):
    host = FakeHost()
    monkeypatch.setattr(github_views, "source_host", lambda platform: host)

    data = _call(
        auth_client,
        "list_source_repositories",
        {"connection_id": str(github_connection.id), "q": "agents", "page": 2},
    )

    assert host.calls == [("repositories", github_connection.id, "agents", 2)]
    assert data == {
        "repositories": [
            {
                "id": 7,
                "full_name": "acme/agents",
                "default_branch": "main",
                "private": True,
            }
        ],
        "next_page": None,
    }


@pytest.mark.django_db
def test_list_source_branches_reaches_the_host(
    auth_client, github_connection, monkeypatch
):
    host = FakeHost()
    monkeypatch.setattr(github_views, "source_host", lambda platform: host)

    data = _call(
        auth_client,
        "list_source_branches",
        {"connection_id": str(github_connection.id), "repository_id": "7"},
    )

    assert host.calls == [("branches", github_connection.id, 7)]
    assert data == {
        "branches": [
            {"name": "main", "is_default": True},
            {"name": "dev", "is_default": False},
        ]
    }
