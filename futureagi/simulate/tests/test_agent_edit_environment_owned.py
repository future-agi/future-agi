"""The Agents-page edit of an agent an environment made is refused, so it cannot
rewrite the provider row of the environment's checked version in place."""

import pytest
from rest_framework import status

from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from simulate.tests.test_agent_versions_api import AGENTS
from simulate.tests.test_harness_connected_versions import _connect

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="vapi",
        api_key="old-key",
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


def _make_environment_owned(version):
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=version)
    runtime.agent_payload = {**runtime.agent_payload, "definition_owner": "environment"}
    runtime.save(update_fields=["agent_payload"])


def _runtime_state(version):
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version=version)
    return runtime.hash, runtime.credential_fingerprints


@pytest.mark.parametrize(
    "body",
    [
        {"api_key": "new-key"},
        {"provider": "retell"},
        {"agent_name": "renamed"},
    ],
)
def test_editing_an_agent_an_environment_made_is_refused(auth_client, agent, body):
    version = _connect(agent)
    _make_environment_owned(version)
    before = _runtime_state(version)

    response = auth_client.put(f"{AGENTS}{agent.id}/edit/", body, format="json")

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "managed_by_environment"
    agent.refresh_from_db()
    assert (agent.agent_name, agent.provider, agent.api_key) == (
        "support",
        "vapi",
        "old-key",
    )
    assert _runtime_state(version) == before
