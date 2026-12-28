"""A stored key goes only to the endpoint it was saved with.

Moving an agent's endpoint URL to another scheme, host or port needs the key
typed again, and a switch away from a voice provider never carries that
provider's key to the new one. Both hold whatever
VOICE_CREDENTIAL_REENTRY_ENFORCED says.
"""

from types import SimpleNamespace

import pytest

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.hosted_runner import _chat_target_credentials

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
OPERATIONS = "/simulate/api/agent-definition-operations/{}/"
SAVED_URL = "https://chat.example.test/v1/chat/completions"
SAVED_KEY = "saved-endpoint-key"
VOICE_KEY = "saved-voice-key"
REENTRY_MESSAGE = "Enter the API key again"


@pytest.fixture
def endpoint_agent(organization, workspace):
    """An OpenAI-compatible text agent whose key was saved with its URL."""
    agent = AgentDefinition.objects.create(
        agent_name="Chat endpoint agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="others",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
        websocket_url=SAVED_URL,
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    # The row the edit flow writes for a provider outside voice storage.
    row = ProviderCredentials.objects.create(
        agent_version=version, provider_type="vapi", api_key=SAVED_KEY
    )
    return SimpleNamespace(agent=agent, version=version, row=row)


@pytest.fixture
def voice_agent(organization, workspace):
    """A Vapi agent with an unstamped stored key, as saved before bindings: on
    its version's row and on the definition."""
    agent = AgentDefinition.objects.create(
        agent_name="Voice agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id="assistant-a",
        api_key=VOICE_KEY,
        contact_number="+12025550123",
        description="Answer the line.",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="assistant-a",
        api_key=VOICE_KEY,
    )
    return SimpleNamespace(agent=agent, version=version, row=row)


def _save(client, agent, how, **fields):
    if how == "put":
        return client.put(
            f"{AGENTS}{agent.id}/edit/",
            {"agent_name": agent.agent_name, "agent_type": agent.agent_type, **fields},
            format="json",
        )
    return client.patch(OPERATIONS.format(agent.id), fields, format="json")


def _stored_key(row):
    return ProviderCredentials.objects.get(pk=row.pk).get_api_key()


def _label_snapshot(version, label):
    snapshot = dict(version.configuration_snapshot or {})
    snapshot["provider"] = label
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(
        configuration_snapshot=snapshot
    )


# ---------------------------------------------------------------------------
# A. Moving the endpoint URL needs the stored key typed again
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["put", "patch"])
@pytest.mark.parametrize(
    "moved_url",
    [
        "https://elsewhere.example.test/v1/chat/completions",
        "http://chat.example.test/v1/chat/completions",
        "https://chat.example.test:8443/v1/chat/completions",
    ],
    ids=["host", "scheme", "port"],
)
def test_moving_the_url_with_a_stored_key_and_no_new_key_is_refused(
    auth_client, endpoint_agent, how, moved_url
):
    response = _save(auth_client, endpoint_agent.agent, how, websocket_url=moved_url)

    assert response.status_code == 400, response.content
    assert REENTRY_MESSAGE in response.content.decode()
    endpoint_agent.agent.refresh_from_db()
    assert endpoint_agent.agent.websocket_url == SAVED_URL
    assert _stored_key(endpoint_agent.row) == SAVED_KEY


def test_moving_the_url_is_refused_with_reentry_enforced_too(
    auth_client, endpoint_agent, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True

    response = _save(
        auth_client,
        endpoint_agent.agent,
        "put",
        websocket_url="https://elsewhere.example.test/v1/chat/completions",
    )

    assert response.status_code == 400, response.content
    assert REENTRY_MESSAGE in response.content.decode()
    endpoint_agent.agent.refresh_from_db()
    assert endpoint_agent.agent.websocket_url == SAVED_URL
    assert _stored_key(endpoint_agent.row) == SAVED_KEY


@pytest.mark.parametrize("how", ["put", "patch"])
def test_a_masked_key_does_not_count_as_typed_again(auth_client, endpoint_agent, how):
    response = _save(
        auth_client,
        endpoint_agent.agent,
        how,
        websocket_url="https://elsewhere.example.test/v1/chat/completions",
        api_key="********",
    )

    assert response.status_code == 400, response.content
    endpoint_agent.agent.refresh_from_db()
    assert endpoint_agent.agent.websocket_url == SAVED_URL
    assert _stored_key(endpoint_agent.row) == SAVED_KEY


def test_a_first_url_for_a_stored_key_needs_the_key_typed_again(
    auth_client, endpoint_agent
):
    AgentDefinition.objects.filter(pk=endpoint_agent.agent.pk).update(
        websocket_url=None
    )
    endpoint_agent.agent.refresh_from_db()

    response = _save(auth_client, endpoint_agent.agent, "put", websocket_url=SAVED_URL)

    assert response.status_code == 400, response.content
    endpoint_agent.agent.refresh_from_db()
    assert not endpoint_agent.agent.websocket_url
    assert _stored_key(endpoint_agent.row) == SAVED_KEY


@pytest.mark.parametrize("how", ["put", "patch"])
def test_moving_the_url_with_a_new_key_typed_is_accepted(
    auth_client, endpoint_agent, how
):
    # Control: a key typed in the same save goes with the new URL.
    moved_url = "https://elsewhere.example.test/v1/chat/completions"

    response = _save(
        auth_client,
        endpoint_agent.agent,
        how,
        websocket_url=moved_url,
        api_key="new-endpoint-key",
    )

    assert response.status_code == 200, response.content
    endpoint_agent.agent.refresh_from_db()
    assert endpoint_agent.agent.websocket_url == moved_url
    assert _stored_key(endpoint_agent.row) == "new-endpoint-key"


@pytest.mark.parametrize("how", ["put", "patch"])
def test_a_path_only_change_keeps_the_stored_key(auth_client, endpoint_agent, how):
    # Control: scheme and host case and the default port are normalised, and
    # the path is not part of the destination.
    same_endpoint = "https://Chat.Example.test:443/v2/chat/completions"

    response = _save(
        auth_client, endpoint_agent.agent, how, websocket_url=same_endpoint
    )

    assert response.status_code == 200, response.content
    endpoint_agent.agent.refresh_from_db()
    assert endpoint_agent.agent.websocket_url == same_endpoint
    assert _stored_key(endpoint_agent.row) == SAVED_KEY


# ---------------------------------------------------------------------------
# D. A switch away from a voice provider does not carry its key
# ---------------------------------------------------------------------------


def _switch_to_text_endpoint(client, agent):
    return client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"agent_name": agent.agent_name, "provider": "others", "agent_type": "text"},
        format="json",
    )


@pytest.mark.parametrize("snapshot_label", ["vapi", ""])
def test_a_switch_to_a_text_endpoint_does_not_carry_the_voice_key(
    auth_client, voice_agent, settings, snapshot_label
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    _label_snapshot(voice_agent.version, snapshot_label)

    response = _switch_to_text_endpoint(auth_client, voice_agent.agent)

    # Leaving a keyed voice provider without a fresh key is always refused.
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credential_destination_changed"
    agent = AgentDefinition.objects.get(pk=voice_agent.agent.pk)
    assert (agent.provider, agent.agent_type) == ("vapi", "voice")
    assert _stored_key(voice_agent.row) == VOICE_KEY
    # Even if an endpoint URL is later set on a keyless switch, no voice key leaks.
    ProviderCredentials.objects.filter(pk=voice_agent.row.pk).update(api_key="")
    AgentDefinition.objects.filter(pk=agent.pk).update(api_key="")
    switched = _switch_to_text_endpoint(auth_client, agent)
    assert switched.status_code == 200, switched.content
    AgentDefinition.objects.filter(pk=agent.pk).update(websocket_url=SAVED_URL)
    agent.refresh_from_db()
    credentials = _chat_target_credentials(agent)
    assert credentials is not None
    assert credentials.api_key == ""


@pytest.mark.parametrize(
    "snapshot_label",
    [
        "",
        # Control: a version whose snapshot names Vapi is refused too.
        "vapi",
    ],
)
def test_a_keyed_switch_to_a_text_endpoint_is_refused_with_reentry_enforced(
    auth_client, voice_agent, settings, snapshot_label
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
    _label_snapshot(voice_agent.version, snapshot_label)

    response = _switch_to_text_endpoint(auth_client, voice_agent.agent)

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "credential_destination_changed"
    agent = AgentDefinition.objects.get(pk=voice_agent.agent.pk)
    assert (agent.provider, agent.agent_type) == ("vapi", "voice")
    assert _stored_key(voice_agent.row) == VOICE_KEY
