"""Support sessions can read connected agents but cannot change them."""

import pytest
from rest_framework import status

from accounts.services.sos_service import start_sos_session
from simulate.models import (
    AgentDefinition,
    AgentScan,
    AgentVersion,
    HarnessAgentVersionRuntime,
)
from simulate.services.harness_agent_versions import create_agent_version
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
CONNECT = "/simulate/agents/connect/"
SCAN = "/simulate/agents/scan/"
COMMIT = "a" * 40


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Support agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def version(agent):
    return create_agent_version(
        agent,
        parent=None,
        env=None,
        source={
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "commit_sha": COMMIT,
            "visibility": "public",
        },
        prompt="You help.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
    )


@pytest.fixture
def scan(organization, workspace, user):
    return AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        source={"kind": "github", "repository": "acme/agent"},
        status=AgentScan.Status.RUNNING,
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="simulate-agent-credentials")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _state(agent):
    return {
        "definitions": list(
            AgentDefinition.objects.filter(pk=agent.pk).values(
                "id", "agent_name", "provider", "assistant_id", "api_key", "deleted"
            )
        ),
        "versions": list(
            AgentVersion.objects.filter(agent_definition=agent).values(
                "id", "version_number", "status", "configuration_snapshot", "deleted"
            )
        ),
        "scans": list(
            AgentScan.objects.filter(organization=agent.organization).values(
                "id", "status", "source", "report", "failure"
            )
        ),
    }


def _assert_support_refusal(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def test_support_session_cannot_change_agent_versions(user, workspace, agent, version):
    client = _support_client(user, workspace)
    before = _state(agent)
    version_url = f"{AGENTS}{agent.id}/versions/{version.id}"
    responses = [
        client.post(
            f"{AGENTS}{agent.id}/versions/change/",
            {"kind": "credentials", "secret_values": {"API_KEY": "new"}},
            format="json",
        ),
        client.post(
            f"{AGENTS}{agent.id}/versions/change/",
            {
                "kind": "move",
                "provider": "vapi",
                "assistant_id": "other-assistant",
                "secret_values": {"VAPI_API_KEY": "new"},
            },
            format="json",
        ),
        client.post(f"{version_url}/production/"),
        client.post(f"{version_url}/retry/"),
        client.post(f"{version_url}/discard/"),
    ]

    for response in responses:
        _assert_support_refusal(response)
    assert _state(agent) == before


def test_support_session_cannot_scan_or_connect_agents(
    user, workspace, agent, scan, settings
):
    settings.HARNESS_AGENT_READING_ENABLED = True
    client = _support_client(user, workspace)
    before = _state(agent)
    source = {
        "kind": "github",
        "repository": "acme/agent",
        "ref": "main",
        "commit_sha": COMMIT,
        "visibility": "public",
    }
    responses = [
        client.post(SCAN, source, format="json"),
        client.post(f"{SCAN}{scan.id}/stop/", {}, format="json"),
        client.post(CONNECT, {**source, "name": "Harbor"}, format="json"),
        client.post(f"{AGENTS}{agent.id}/found-check/", {}, format="json"),
    ]

    for response in responses:
        _assert_support_refusal(response)
    assert _state(agent) == before


def test_support_session_can_read_agent_versions_and_connect_availability(
    user, workspace, agent, version
):
    client = _support_client(user, workspace)

    values = client.get(f"{AGENTS}{agent.id}/versions/{version.id}/values/")
    availability = client.get(f"{CONNECT}availability/")
    connected = client.get(
        "/simulate/agents/connected/",
        {"connector": "vapi", "assistant_id": "assistant"},
    )

    assert values.status_code == status.HTTP_200_OK, values.content
    assert availability.status_code == status.HTTP_200_OK, availability.content
    assert connected.status_code == status.HTTP_200_OK, connected.content


def test_normal_session_writes_still_succeed(user, workspace, agent, version):
    client = sign_in(user, workspace=workspace)
    before = AgentVersion.objects.filter(agent_definition=agent).count()

    response = client.post(
        f"{AGENTS}{agent.id}/versions/change/",
        {"kind": "credentials", "secret_values": {"API_KEY": "normal"}},
        format="json",
    )

    assert response.status_code in (status.HTTP_200_OK, status.HTTP_202_ACCEPTED), (
        response.content
    )
    assert AgentVersion.objects.filter(agent_definition=agent).count() == before + 1
