"""Agents saved before agents kept a workspace are read from the organization's
default workspace only; an agent with a workspace still matches it exactly."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.workspace import Workspace
from ee.voice.exceptions import VapiApiError
from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.models.run_test import RunTest
from simulate.services.agent_definition import resolve_stored_api_key
from simulate.services.agent_versions import connected_payload
from simulate.services.harness_agent_versions import create_agent_version
from simulate.tests.test_build_from_agent import NUDGE, _link_project, _owned_by
from simulate.tests.test_harness_agent_creation import _body, _post
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.views.chat_simulation import RunTestNameView
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

OPERATIONS = "/simulate/api/agent-definition-operations/{}/"
FETCH = "/simulate/api/agent-definition-operations/fetch_assistant_from_provider/"
RUN_TEST_BY_NAME = "/simulate/run-tests/get-id-by-name/{}/"
STORED_KEY = "sk-real-key-12345"


def _other_workspace(organization, user, name="Other workspace"):
    return Workspace.objects.create(
        name=name,
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _voice_agent(organization, workspace, name="Front desk"):
    return AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="vapi",
        agent_type="voice",
        agent_name=name,
        description="Initial settings",
        contact_number="+12025550123",
        inbound=True,
    )


def _without_workspace(agent):
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(workspace=None)
    agent.refresh_from_db()
    return agent


def _keyed_agent(organization, workspace):
    agent = _voice_agent(organization, workspace)
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type=ProviderCredentials.ProviderType.VAPI,
        api_key=STORED_KEY,
    )
    return agent


def _run_test(organization, workspace, name, *, created_at):
    run_test = RunTest.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    updates = {"created_at": created_at}
    if workspace is None:
        updates["workspace"] = None
    RunTest.no_workspace_objects.filter(pk=run_test.pk).update(**updates)
    return run_test


def test_patch_saves_an_agent_without_a_workspace_from_the_default_workspace(
    auth_client, organization, workspace
):
    """The agent has no workspace and its current version has the default one."""
    agent = _voice_agent(organization, workspace)
    version = agent.create_version("Initial", "First version", status="active")
    _without_workspace(agent)
    assert version.workspace_id == workspace.id

    response = auth_client.patch(
        OPERATIONS.format(agent.pk),
        {"description": "Updated settings"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    agent.refresh_from_db()
    assert agent.description == "Updated settings"


def test_patch_from_another_workspace_does_not_reach_an_agent_without_a_workspace(
    auth_client, organization, workspace, user
):
    agent = _voice_agent(organization, workspace)
    agent.create_version("Initial", "First version", status="active")
    _without_workspace(agent)
    auth_client.set_workspace(_other_workspace(organization, user))

    response = auth_client.patch(
        OPERATIONS.format(agent.pk),
        {"description": "Updated settings"},
        format="json",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    agent.refresh_from_db()
    assert agent.description == "Initial settings"


def test_patch_saves_an_agent_in_its_own_workspace(auth_client, organization, user):
    other = _other_workspace(organization, user)
    agent = _voice_agent(organization, other)
    agent.create_version("Initial", "First version", status="active")
    auth_client.set_workspace(other)

    response = auth_client.patch(
        OPERATIONS.format(agent.pk),
        {"description": "Updated settings"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    agent.refresh_from_db()
    assert agent.description == "Updated settings"
    assert agent.workspace_id == other.id


def test_stored_key_of_an_agent_without_a_workspace_resolves_from_the_default_workspace(
    organization, workspace
):
    agent = _without_workspace(_keyed_agent(organization, workspace))

    key = resolve_stored_api_key(
        organization=organization,
        provider="vapi",
        workspace=workspace,
        agent_id=str(agent.id),
    )

    assert key == STORED_KEY


def test_stored_key_of_an_agent_without_a_workspace_stays_hidden_from_another_workspace(
    organization, workspace, user
):
    agent = _without_workspace(_keyed_agent(organization, workspace))

    key = resolve_stored_api_key(
        organization=organization,
        provider="vapi",
        workspace=_other_workspace(organization, user),
        agent_id=str(agent.id),
    )

    assert key is None


def test_stored_key_of_an_agent_with_a_workspace_resolves_only_there(
    organization, workspace, user
):
    agent = _keyed_agent(organization, workspace)

    def resolve(scope):
        return resolve_stored_api_key(
            organization=organization,
            provider="vapi",
            workspace=scope,
            agent_id=str(agent.id),
        )

    assert resolve(workspace) == STORED_KEY
    assert resolve(_other_workspace(organization, user)) is None


def test_run_test_name_skips_a_newer_run_in_another_workspace(
    auth_client, organization, workspace, user
):
    now = timezone.now()
    own = _run_test(
        organization, workspace, "Shared run", created_at=now - timedelta(hours=1)
    )
    _run_test(
        organization,
        _other_workspace(organization, user),
        "Shared run",
        created_at=now,
    )

    response = auth_client.get(RUN_TEST_BY_NAME.format("Shared run"))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["run_test_id"] == str(own.id)


def test_run_test_name_finds_a_run_without_a_workspace_from_the_default_workspace(
    auth_client, organization
):
    run_test = _run_test(organization, None, "Older run", created_at=timezone.now())

    response = auth_client.get(RUN_TEST_BY_NAME.format("Older run"))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["run_test_id"] == str(run_test.id)


def test_run_test_name_from_another_workspace_skips_a_run_without_a_workspace(
    auth_client, organization, user
):
    _run_test(organization, None, "Older run", created_at=timezone.now())
    auth_client.set_workspace(_other_workspace(organization, user))

    response = auth_client.get(RUN_TEST_BY_NAME.format("Older run"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Run test not found" in str(response.json())


def test_run_test_name_rejects_a_name_two_runs_share_in_the_workspace(
    auth_client, organization, workspace
):
    now = timezone.now()
    _run_test(organization, workspace, "Repeated run", created_at=now)
    _run_test(
        organization, workspace, "Repeated run", created_at=now - timedelta(days=1)
    )

    response = auth_client.get(RUN_TEST_BY_NAME.format("Repeated run"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "2 run tests are named 'Repeated run' in your workspace" in str(
        response.json().get("detail") or response.json().get("result")
    )


def test_run_test_name_without_a_workspace_names_the_organization(
    organization, workspace, user
):
    """An Owner whose request resolved no workspace reads every workspace of
    the organization, so a name two of its workspaces share is ambiguous
    there, and the refusal says so."""
    now = timezone.now()
    _run_test(organization, workspace, "Shared run", created_at=now)
    _run_test(
        organization,
        _other_workspace(organization, user),
        "Shared run",
        created_at=now - timedelta(hours=1),
    )

    clear_workspace_context()
    request = APIRequestFactory().get(RUN_TEST_BY_NAME.format("Shared run"))
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    set_workspace_context(workspace=None, organization=organization, user=user)
    try:
        response = RunTestNameView.as_view()(request, run_test_name="Shared run")
    finally:
        clear_workspace_context()

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    message = str(response.data)
    assert "2 run tests are named 'Shared run' in your organization" in message
    assert "in your workspace" not in message


def _fetch(auth_client, agent, *, assistant=None, error=None):
    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch("simulate.views.agent_definition.VapiService") as vapi,
    ):
        service = MagicMock()
        if error is not None:
            service.get_assistant.side_effect = error
        else:
            service.get_assistant.return_value = assistant
        vapi.return_value = service
        return auth_client.post(
            FETCH,
            {
                "api_key": "key_123",
                "assistant_id": "asst_123",
                "provider": "vapi",
                "agent_id": str(agent.id),
            },
            format="json",
        )


@pytest.mark.parametrize(
    "assistant",
    [
        {"name": "Support Bot", "model": {"messages": [{"role": "user"}]}},
        {"name": "Support Bot", "model": {}},
        {"name": "Support Bot"},
    ],
)
def test_fetch_a_vapi_assistant_without_a_system_message_returns_an_empty_prompt(
    auth_client, organization, workspace, assistant
):
    agent = _voice_agent(organization, workspace)

    response = _fetch(auth_client, agent, assistant=assistant)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["name"] == "Support Bot"
    assert response.json()["result"]["prompt"] == ""


def test_fetch_a_vapi_assistant_with_a_system_message_returns_its_prompt(
    auth_client, organization, workspace
):
    agent = _voice_agent(organization, workspace)
    assistant = {
        "name": "Support Bot",
        "model": {
            "messages": [
                {"role": "user", "content": "Hi"},
                {"role": "system", "content": "You are a helpful assistant."},
            ]
        },
    }

    response = _fetch(auth_client, agent, assistant=assistant)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["prompt"] == "You are a helpful assistant."


def test_fetch_when_the_provider_limits_requests_is_rate_limited(
    auth_client, organization, workspace
):
    agent = _voice_agent(organization, workspace)
    limited = VapiApiError(
        message="Failed to get assistant: rate limited",
        status_code=429,
        action="get assistant",
    )

    response = _fetch(auth_client, agent, error=limited)

    assert response.status_code == status.HTTP_502_BAD_GATEWAY
    assert response.json()["code"] == "assistant_sync_provider_failed"


@pytest.mark.parametrize(
    "error",
    [
        VapiApiError(
            message="Failed to get assistant: unavailable",
            status_code=503,
            action="get assistant",
        ),
        requests.ConnectionError("connection refused"),
    ],
)
def test_fetch_when_the_provider_is_down_is_provider_unavailable(
    auth_client, organization, workspace, error
):
    agent = _voice_agent(organization, workspace)

    response = _fetch(auth_client, agent, error=error)

    assert response.status_code == status.HTTP_502_BAD_GATEWAY
    assert response.json()["code"] == "assistant_sync_provider_failed"


def test_fetch_with_a_rejected_key_still_asks_to_recheck_it(
    auth_client, organization, workspace
):
    agent = _voice_agent(organization, workspace)
    rejected = VapiApiError(
        message="Failed to get assistant: unauthorized",
        status_code=401,
        action="get assistant",
    )

    response = _fetch(auth_client, agent, error=rejected)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "The provider rejected this API key" in str(response.json())


@pytest.fixture
def versioning(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.HARNESS_PROVIDER = "hosted"


def _build_version(client, workspace, definition, version):
    return _post(
        client,
        workspace,
        _body(
            source={"kind": "provider", "visibility": "public"},
            metadata={
                "agent_definition_id": str(definition.id),
                "agent_version_id": str(version.id),
            },
        ),
    )


def test_build_refusal_names_a_version_with_no_checked_settings(
    versioning, client, user, workspace, gates
):
    definition = AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description="p", commit_message="no checked settings", status="active"
    )

    built = _build_version(client, workspace, definition, version)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["reason"] == "unchecked"
    assert body["agent_version_id"] == str(version.id)
    assert body["message"] == (
        "This agent version can't be built from here: it has no checked settings"
        " to build from, and this agent's source can't be synced"
    )


def test_build_refusal_of_another_workspaces_agent_gives_no_advice_for_it(
    versioning, client, user, organization, workspace, gates
):
    definition = AgentDefinition.objects.create(
        agent_name="harbor",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description="p", commit_message="no checked settings", status="active"
    )
    AgentDefinition.no_workspace_objects.filter(id=definition.id).update(
        workspace=_other_workspace(organization, user)
    )

    built = _build_version(client, workspace, definition, version)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["reason"] == "unchecked"
    assert body["message"] == (
        "This agent version can't be built from here: it has no checked settings"
        " to build from"
    )


def test_build_refusal_names_an_agent_not_connected_on_the_agents_page(
    versioning, client, user, workspace, gates
):
    definition = AgentDefinition.objects.create(
        agent_name="harbor",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id="asst-1",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    version = create_agent_version(
        definition,
        parent=None,
        env=None,
        source={"kind": "provider"},
        agent_payload=connected_payload(
            "vapi", target="asst-1", inbound=True, speaks_first=False
        ),
        secret_values={"VAPI_API_KEY": "val-vapi-1"},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
    )
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()
    _owned_by(version, None)
    _link_project(definition, prefix="hosted-prod")

    built = _build_version(client, workspace, definition, version)

    assert built.status_code == status.HTTP_409_CONFLICT, built.content
    body = built.json()
    assert body["error"] == "version_not_buildable"
    assert body["reason"] == "unowned"
    assert body["message"] == (
        "This agent version can't be built from here: its agent is not connected"
        " on the Agents page. Connect the agent to make a version that can be"
        " built"
    )


@pytest.mark.parametrize("without_workspace", [False, True])
def test_versions_list_marks_only_the_newest_version_latest(
    auth_client, organization, workspace, without_workspace
):
    agent = _voice_agent(organization, workspace)
    first = agent.create_version(
        description="Initial version",
        commit_message="First version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    second = agent.create_version(
        description="Second version",
        commit_message="Second version",
        status=AgentVersion.StatusChoices.ARCHIVED,
    )
    if without_workspace:
        _without_workspace(agent)
        AgentVersion.no_workspace_objects.filter(agent_definition=agent).update(
            workspace=None
        )

    response = auth_client.get(f"/simulate/agent-definitions/{agent.id}/versions/")

    assert response.status_code == status.HTTP_200_OK, response.content
    latest = {row["id"]: row["is_latest"] for row in response.json()["results"]}
    assert latest == {str(second.id): True, str(first.id): False}
