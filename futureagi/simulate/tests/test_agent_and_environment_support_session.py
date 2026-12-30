"""Support sessions cannot change agents, their provider keys or environments."""

import uuid

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status

from accounts.services.sos_service import start_sos_session
from simulate.models import AgentDefinition, AgentVersion, HostedHarnessJob
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
OPERATIONS = "/simulate/api/agent-definition-operations/"
JOBS = "/simulate/api/harness-jobs/"
NEW_AGENT = {
    "agent_name": "New voice agent",
    "agent_type": "voice",
    "provider": "vapi",
    "contact_number": "+12345678901",
    "inbound": True,
    "commit_message": "Initial version",
    "languages": ["en"],
    "description": "A new voice agent",
}


@pytest.fixture
def support(user, workspace):
    access = start_sos_session(user, source="simulate-agents")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def owner(user, workspace):
    return sign_in(user, workspace=workspace)


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Customer agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


def _rows(model):
    manager = getattr(model, "no_workspace_objects", model.objects)
    return list(manager.order_by("pk").values())


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def test_support_session_cannot_write_agents(support, agent):
    before = (_rows(AgentDefinition), _rows(AgentVersion))
    operation = f"{OPERATIONS}{agent.id}/"

    for response in (
        support.post(f"{AGENTS}create/", NEW_AGENT, format="json"),
        support.put(
            f"{AGENTS}{agent.id}/edit/", {"api_key": "synthetic"}, format="json"
        ),
        support.delete(f"{AGENTS}{agent.id}/delete/"),
        support.delete(AGENTS, {"agent_ids": [str(agent.id)]}, format="json"),
        support.post(OPERATIONS, NEW_AGENT, format="json"),
        support.put(operation, {"api_key": "synthetic"}, format="json"),
        support.patch(operation, {"api_key": "synthetic"}, format="json"),
        support.delete(operation),
        support.post(
            f"{OPERATIONS}fetch_assistant_from_provider/",
            {"provider": "vapi", "api_key": "synthetic", "assistant_id": "a"},
            format="json",
        ),
    ):
        _assert_refused(response)

    assert (_rows(AgentDefinition), _rows(AgentVersion)) == before


def test_support_session_reads_agents(support, agent):
    for url in (AGENTS, f"{AGENTS}{agent.id}/", OPERATIONS, f"{OPERATIONS}{agent.id}/"):
        response = support.get(url)
        assert response.status_code == status.HTTP_200_OK, (url, response.content)


def test_owner_still_creates_and_deletes_an_agent(owner, agent):
    created = owner.post(f"{AGENTS}create/", NEW_AGENT, format="json")
    deleted = owner.delete(f"{AGENTS}{agent.id}/delete/")

    assert created.status_code == status.HTTP_201_CREATED, created.content
    assert deleted.status_code == status.HTTP_200_OK, deleted.content


def test_support_session_cannot_write_environments(support, user, workspace):
    environment = _job(user, workspace, SUITE)
    before = _rows(HostedHarnessJob)
    detail = f"{JOBS}{environment.id}/"

    responses = [
        support.post(
            f"{JOBS}secret-values/",
            {
                "environment_id": str(environment.id),
                "environment_values": {"OPENAI_API_KEY": "synthetic"},
            },
            format="json",
        ),
        support.post(
            f"{JOBS}secret-files/",
            {
                "file": SimpleUploadedFile("key.json", b"{}"),
                "environment_name": "GOOGLE_APPLICATION_CREDENTIALS",
            },
            format="multipart",
        ),
        support.post(
            f"{detail}build-questions/{uuid.uuid4()}/secret/",
            {"value": "synthetic"},
            format="json",
        ),
        support.post(JOBS, {}, format="json"),
        support.post(f"{JOBS}preflight/", {}, format="json"),
        *(
            support.post(f"{detail}{action}/", {}, format="json")
            for action in ("cancel", "adjust", "extend", "runs", "scenarios/amend")
        ),
    ]

    for response in responses:
        _assert_refused(response)
    assert _rows(HostedHarnessJob) == before


def test_support_session_reads_environments(support, user, workspace):
    listed = support.get(JOBS)
    environment = _job(user, workspace, SUITE)
    scenarios = support.get(f"{JOBS}{environment.id}/scenarios/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert scenarios.status_code == status.HTTP_200_OK, scenarios.content


def test_owner_still_reaches_the_secret_routes(owner):
    """The person's own sign-in passes the guard: the request is judged on its body."""
    response = owner.post(
        f"{JOBS}secret-values/",
        {
            "environment_id": str(uuid.uuid4()),
            "environment_values": {"OPENAI_API_KEY": "synthetic"},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
