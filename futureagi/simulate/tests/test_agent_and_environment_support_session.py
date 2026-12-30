"""Support sessions cannot change agents, their provider keys or environments."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.response import Response

from accounts.models import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from simulate.models import AgentDefinition, AgentVersion, HostedHarnessJob
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.harness_environment import environment_name
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from simulate.views.harness_environment import HarnessEnvironmentViewSet
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
OPERATIONS = "/simulate/api/agent-definition-operations/"
JOBS = "/simulate/api/harness-jobs/"
ENVIRONMENTS = "/simulate/api/harness-environments/"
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
def api_key(user, workspace):
    """The organization's own full key, as an integration sends it."""
    key = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Customer agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def voice_agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Customer voice agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="The customer's own agent",
        provider="vapi",
        api_key="synthetic-saved",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def versions(voice_agent):
    """The agent's archived first version and its active second one."""
    return [
        voice_agent.create_version(
            description=text, commit_message=text, status=version_status
        )
        for text, version_status in (
            ("First", AgentVersion.StatusChoices.ARCHIVED),
            ("Second", AgentVersion.StatusChoices.ACTIVE),
        )
    ]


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


def test_support_session_cannot_write_agent_versions(support, voice_agent, versions):
    """A new version can carry provider keys, and making one live changes the agent."""
    before = (_rows(AgentDefinition), _rows(AgentVersion), _rows(ProviderCredentials))
    base = f"{AGENTS}{voice_agent.id}/versions/"

    for response in (
        support.post(
            f"{base}create/",
            {"commit_message": "New key", "api_key": "synthetic-other"},
            format="json",
        ),
        support.post(
            f"{base}create/",
            {
                "commit_message": "New LiveKit keys",
                "livekit_url": "wss://example.com",
                "livekit_api_key": "synthetic-other",
                "livekit_api_secret": "synthetic-other",
            },
            format="json",
        ),
        support.post(f"{base}{versions[0].id}/activate/"),
        support.post(f"{base}{versions[0].id}/restore/"),
    ):
        _assert_refused(response)

    after = (_rows(AgentDefinition), _rows(AgentVersion), _rows(ProviderCredentials))
    assert after == before


def test_support_session_reads_agent_versions(support, voice_agent, versions):
    base = f"{AGENTS}{voice_agent.id}/versions/"
    for url in (base, f"{base}{versions[0].id}/"):
        response = support.get(url)
        assert response.status_code == status.HTTP_200_OK, (url, response.content)


@pytest.mark.parametrize("caller", ["owner", "api_key"])
def test_customer_still_writes_agent_versions(request, voice_agent, versions, caller):
    client = request.getfixturevalue(caller)
    base = f"{AGENTS}{voice_agent.id}/versions/"

    created = client.post(
        f"{base}create/",
        {"commit_message": "New key", "api_key": "synthetic-other"},
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    voice_agent.refresh_from_db()
    assert voice_agent.api_key == "synthetic-other"

    activated = client.post(f"{base}{versions[0].id}/activate/")
    assert activated.status_code == status.HTTP_200_OK, activated.content
    versions[0].refresh_from_db()
    assert versions[0].status == AgentVersion.StatusChoices.ACTIVE

    restored = client.post(f"{base}{versions[1].id}/restore/")
    assert restored.status_code == status.HTTP_200_OK, restored.content


def test_support_session_cannot_change_or_run_an_environment(support, user, workspace):
    environment = _job(user, workspace, SUITE)
    before = _rows(HostedHarnessJob)
    detail = f"{ENVIRONMENTS}{environment.id}/"

    for response in (
        support.patch(detail, {"name": "Renamed"}, format="json"),
        support.patch(detail, {"start_command": "env"}, format="json"),
        support.patch(
            detail, {"allowed_egress_domains": ["example.com"]}, format="json"
        ),
        support.patch(f"{detail}surface-sites/", {}, format="json"),
        support.put(f"{detail}observability/", {}, format="json"),
        support.post(f"{detail}run/", {}, format="json"),
        support.post(f"{detail}versions/agent/", {}, format="json"),
        support.post(f"{detail}secrets/compare/", {}, format="json"),
        support.post(f"{detail}drafts/validate/", {}, format="json"),
        support.post(
            f"{detail}scenarios/one/starting-records/rework/", {}, format="json"
        ),
        support.delete(detail),
    ):
        _assert_refused(response)

    assert _rows(HostedHarnessJob) == before


def test_every_environment_write_refuses_support_sessions():
    """A write added to the environments surface later is covered as well."""
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        view = HarnessEnvironmentViewSet()
        view.request = SimpleNamespace(method=method)
        assert any(
            isinstance(permission, RefusesSupportSession)
            for permission in view.get_permissions()
        ), method


def test_support_session_reads_an_environment(support, user, workspace):
    environment = _job(user, workspace, SUITE)
    for url in (ENVIRONMENTS, f"{ENVIRONMENTS}{environment.id}/"):
        response = support.get(url)
        assert response.status_code == status.HTTP_200_OK, (url, response.content)


@pytest.mark.parametrize("caller", ["owner", "api_key"])
def test_customer_still_changes_runs_and_deletes_an_environment(
    request, user, workspace, caller
):
    client = request.getfixturevalue(caller)
    environment = _job(user, workspace, SUITE)
    detail = f"{ENVIRONMENTS}{environment.id}/"

    renamed = client.patch(detail, {"name": "Renamed"}, format="json")
    assert renamed.status_code == status.HTTP_200_OK, renamed.content
    environment.refresh_from_db()
    assert environment_name(environment) == "Renamed"

    with patch("simulate.views.harness_environment.get_harness_provider") as provider:
        provider.return_value.run.return_value = Response(
            {}, status=status.HTTP_202_ACCEPTED
        )
        started = client.post(f"{detail}run/", {}, format="json")
    assert started.status_code == status.HTTP_202_ACCEPTED, started.content

    deleted = client.delete(detail)
    assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.content
