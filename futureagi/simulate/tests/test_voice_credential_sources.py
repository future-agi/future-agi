from unittest.mock import Mock
from uuid import uuid4

import pytest

from accounts.models import Organization, Workspace
from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from tracer.services.observability_providers import ObservabilityService

pytestmark = pytest.mark.django_db

# Different synthetic values with exactly the same display mask.
OLDER = "demo-archived-0000"
CURRENT = "demo-active-0000"
ACTIONS = ("verify_api_key", "verify_assistant_id", "save")


@pytest.fixture
def versions(organization, workspace):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Versioned voice agent",
        agent_type="voice",
        provider="retell",
        assistant_id="current",
        inbound=True,
        languages=["en"],
    )
    made = []
    for status, key, assistant in [
        (AgentVersion.StatusChoices.ARCHIVED, OLDER, "older"),
        (AgentVersion.StatusChoices.ACTIVE, CURRENT, "current"),
    ]:
        version = agent.create_version("source", "source", status=status)
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type="retell",
            assistant_id=assistant,
            api_key=key,
        )
        made.append(version)
    return agent, made[0], made[1]


@pytest.fixture
def vendor(monkeypatch):
    calls = Mock(return_value=200)
    for action in ACTIONS[:2]:
        monkeypatch.setattr(ObservabilityService, action, calls)
    return calls


def submit(client, action, agent, **fields):
    body = {"provider": "retell", "api_key": mask_key(OLDER), **fields}
    if action == "save":
        body["description"] = "selected version"
        path = f"/simulate/agent-definitions/{agent.id}/versions/create/"
    else:
        path = f"/tracer/observability-provider/{action}/"
        body["agent_id"] = str(agent.id)
        if action == "verify_assistant_id":
            body["assistant_id"] = "older"
    return client.post(path, body, format="json")


@pytest.mark.parametrize("action", ACTIONS)
def test_older_source_with_the_same_mask(auth_client, versions, vendor, action):
    agent, older, current = versions
    response = submit(auth_client, action, agent, source_version_id=str(older.id))
    if action == "save":
        assert response.status_code == 201, response.data
        row = AgentVersion.objects.get(id=response.data["version"]["id"]).credentials
        assert (row.get_api_key(), row.assistant_id) == (OLDER, "older")
        unchanged = ProviderCredentials.objects.get(agent_version=current)
        assert unchanged.get_api_key() == CURRENT
    else:
        assert response.status_code == 200, response.data
        assert vendor.call_args.kwargs["api_key"] == OLDER
    assert OLDER not in str(response.data)


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("outside", ["missing", "agent", "workspace", "organization"])
def test_an_explicit_unavailable_source_never_falls_back(
    auth_client, versions, vendor, action, outside, user
):
    agent, older, current = versions
    source_id = older.id
    if outside == "missing":
        source_id = uuid4()
    elif outside == "agent":
        other = AgentDefinition.objects.create(
            organization=agent.organization,
            workspace=agent.workspace,
            agent_name="Another agent",
            inbound=True,
        )
        AgentVersion.objects.filter(pk=older.pk).update(agent_definition=other)
    elif outside == "workspace":
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other workspace", organization=agent.organization, created_by=user
        )
        AgentVersion.objects.filter(pk=older.pk).update(workspace=other_workspace)
    else:
        other_org = Organization.objects.create(name="Other organization")
        AgentVersion.objects.filter(pk=older.pk).update(organization=other_org)

    # Even a freshly typed key does not turn an explicit ID into an omission.
    response = submit(
        auth_client, action, agent, source_version_id=str(source_id), api_key="new-key"
    )
    assert response.status_code == 400
    assert "Source version not found for this agent" in str(response.data)
    vendor.assert_not_called()
    agent.refresh_from_db()
    assert agent.description != "selected version"
    assert agent.active_version.pk == current.pk


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("changed", [{"api_key": "demo...1111"}, {"provider": "bland"}])
def test_source_requires_the_displayed_mask_and_destination(
    auth_client, versions, vendor, action, changed
):
    agent, older, current = versions
    response = submit(
        auth_client, action, agent, source_version_id=str(older.pk), **changed
    )
    assert response.status_code == 400
    assert "selected version and provider" in str(response.data)
    assert agent.active_version.pk == current.pk
    vendor.assert_not_called()


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("has_active", [True, False])
def test_omitting_source_in_default_workspace_includes_legacy_rows(
    auth_client, versions, vendor, action, has_active
):
    agent, older, current = versions
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(workspace=None)
    versions_qs = AgentVersion.no_workspace_objects.filter(agent_definition=agent)
    versions_qs.update(workspace=None, status="archived")
    if has_active:
        versions_qs.filter(pk=older.pk).update(status="active")
    expected = OLDER if has_active else CURRENT
    response = submit(auth_client, action, agent)
    if action == "save":
        assert response.status_code == 201, response.data
        assert agent.active_version.credentials.get_api_key() == expected
    else:
        assert response.status_code == 200, response.data
        assert vendor.call_args.kwargs["api_key"] == expected


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("source_id", [None, "", "not-a-uuid"])
def test_an_invalid_source_field_is_not_an_omission(
    auth_client, versions, vendor, action, source_id
):
    agent, _, current = versions
    response = submit(auth_client, action, agent, source_version_id=source_id)
    assert response.status_code == 400
    assert "source_version_id" in str(response.data)
    assert "Unknown field" not in str(response.data)
    vendor.assert_not_called()
    assert agent.active_version.pk == current.pk
