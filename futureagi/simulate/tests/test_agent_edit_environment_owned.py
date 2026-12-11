"""An agent an environment made is changed only from that environment. The edit
route, the operations update and the older version routes all refuse it, so none
rewrites its provider row in place or moves its versions."""

import pytest
from rest_framework import status

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.voice_binding import MARKER

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
OPERATIONS = "/simulate/api/agent-definition-operations/"
KEY = "first-example-value"
ROTATED = "rotated-example-key"
REFUSED = "An environment manages this agent; change it from there"


@pytest.fixture(autouse=True)
def reentry_enforced(settings):
    # As in the voice binding tests: a typed key is stamped and rotates in place.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        provider="vapi",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        agent_name="support",
        description="Initial settings",
        contact_number="+12025550123",
        inbound=True,
    )


@pytest.fixture
def version(auth_client, agent):
    version = agent.create_version("Initial", "First version", status="active")
    # Saved through the edit route, so the version has its own provider row.
    saved = auth_client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"provider": "vapi", "assistant_id": "assistant-a", "api_key": KEY},
        format="json",
    )
    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert _binding(version)[2] == KEY
    return version


def _owned_by(version, owner):
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=version.agent_definition,
        organization=version.organization,
        workspace=version.workspace,
        hash="sha256:" + "e" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        agent_payload={"definition_owner": owner},
    )


@pytest.fixture
def checked(version):
    """The version an environment made the agent with."""
    _owned_by(version, "environment")
    return version


def _binding(version):
    """The provider row's id and revision named in the snapshot, and its key."""
    version.refresh_from_db()
    marker = version.configuration_snapshot[MARKER]
    return marker["row"], marker["revision"], version.credentials.get_api_key()


def _stored(agent, version):
    """The agent's row, its versions, their provider rows and the current binding."""
    versions = AgentVersion.no_workspace_objects.filter(agent_definition=agent)
    rows = ProviderCredentials.objects.filter(agent_version__agent_definition=agent)
    return (
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).values().get(),
        list(versions.order_by("version_number").values()),
        list(rows.order_by("pk").values()),
        _binding(version),
    )


def _assert_refused(response):
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    body = response.json()
    assert (body["code"], body["message"]) == ("managed_by_environment", REFUSED)


@pytest.mark.parametrize(
    "body",
    [
        {"api_key": "new-key"},
        {"provider": "retell"},
        {"agent_name": "renamed"},
        # The route refuses before it checks the values, so a bad one is refused too.
        {"contact_number": "not-a-phone"},
    ],
)
def test_editing_an_agent_an_environment_made_is_refused(
    auth_client, agent, checked, body
):
    before = _stored(agent, checked)

    response = auth_client.put(f"{AGENTS}{agent.id}/edit/", body, format="json")

    _assert_refused(response)
    assert _stored(agent, checked) == before


@pytest.mark.parametrize(
    ("method", "body"),
    [
        (
            "put",
            {
                "agent_name": "renamed",
                "agent_type": "voice",
                "provider": "vapi",
                "inbound": True,
                "languages": ["en"],
                "description": "New settings",
                "contact_number": "+12025550123",
                "assistant_id": "assistant-a",
                "api_key": ROTATED,
            },
        ),
        ("patch", {"api_key": ROTATED}),
    ],
)
def test_the_operations_update_of_an_agent_an_environment_made_is_refused(
    auth_client, agent, checked, method, body
):
    before = _stored(agent, checked)

    response = getattr(auth_client, method)(
        f"{OPERATIONS}{agent.id}/", body, format="json"
    )

    _assert_refused(response)
    assert _stored(agent, checked) == before


def test_a_version_made_on_the_old_agent_page_is_refused(auth_client, agent, checked):
    before = _stored(agent, checked)

    response = auth_client.post(
        f"{AGENTS}{agent.id}/versions/create/",
        {"commit_message": "from the old page"},
        format="json",
    )

    _assert_refused(response)
    assert _stored(agent, checked) == before


def test_activating_another_version_on_the_old_agent_page_is_refused(
    auth_client, agent, checked
):
    # Activating it would archive the version the environment checked.
    other = agent.create_version("Second", "Second version")
    before = _stored(agent, checked)

    response = auth_client.post(f"{AGENTS}{agent.id}/versions/{other.id}/activate/")

    _assert_refused(response)
    assert _stored(agent, checked) == before


def test_restoring_a_version_on_the_old_agent_page_is_refused(
    auth_client, agent, checked
):
    # A restore would write the version's settings back over these.
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
        description="Current settings"
    )
    before = _stored(agent, checked)

    response = auth_client.post(f"{AGENTS}{agent.id}/versions/{checked.id}/restore/")

    _assert_refused(response)
    assert _stored(agent, checked) == before


@pytest.mark.parametrize("owner", [None, "connected"])
def test_an_agent_no_environment_made_is_still_edited_here(
    auth_client, agent, version, owner
):
    if owner is not None:
        _owned_by(version, owner)
    row, revision, _ = _binding(version)

    response = auth_client.put(
        f"{AGENTS}{agent.id}/edit/", {"api_key": ROTATED}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    after_row, after_revision, key = _binding(version)
    assert (after_row, key) == (row, ROTATED)
    assert after_revision != revision
