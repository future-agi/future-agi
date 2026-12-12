"""Moving an agent's endpoint clears every key stored for the old one.

A key typed in the moving save stays on the row and the definition that took it.
Every other stored key of the agent goes: on its version rows (drafts and older
versions included), its legacy row, its definition, and the endpoint key
entries of its harness credential sets. The same holds when the agent leaves a
voice provider. A run built before a move does not send the moved agent's key to
the old endpoint, and a harness build sends the key only to the agent's own https
endpoint.
"""

import asyncio
import uuid
from unittest.mock import patch

import pytest
from temporalio.exceptions import ApplicationError

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.harness_agent_versions import (
    CredentialFile,
    CredentialSet,
    _encode,
    credential_set,
)
from simulate.services.harness_credentials import agent_version_secret_ref
from simulate.services.harness_releases import connected_agent_connection
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import PlatformSecretResolver
from simulate.services.hosted_runner import _build_target, _chat_target_credentials
from simulate.services.sandbox_logs import _resolve_host_from_parts
from simulate.temporal.activities.hosted_runner import _resolve_target_secret_env

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
OPERATIONS = "/simulate/api/agent-definition-operations/{}/"
SAVED_URL = "https://chat.example.test/v1/chat/completions"
MOVED_URL = "https://elsewhere.example.test/v1/chat/completions"
SAVED_KEY = "saved-endpoint-key"
VOICE_KEY = "saved-voice-key"
TYPED_KEY = "x"
UNREADABLE_URL = "https://[::1/v1/chat/completions"
TARGET_KEY = "ALK_RUNNER_TARGET_API_KEY"
ACTIVE = AgentVersion.StatusChoices.ACTIVE
DRAFT = AgentVersion.StatusChoices.DRAFT
ARCHIVED = AgentVersion.StatusChoices.ARCHIVED


def _agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Chat endpoint agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="others",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
        websocket_url=SAVED_URL,
    )


def _voice_agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Voice agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id="assistant-a",
        contact_number="+12025550123",
        description="Answer the line.",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


def _version(agent, status, *, key=SAVED_KEY):
    """A version with its own credential row, as the edit flow writes it for a
    provider outside voice storage."""
    version = agent.create_version(description="v", commit_message="v", status=status)
    row = ProviderCredentials.objects.create(
        agent_version=version, provider_type="vapi", api_key=key
    )
    return version, row


def _credential_set(agent, version, env, files=()):
    return HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=agent.organization,
        workspace=agent.workspace,
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        source={},
        agent_payload={},
        hash="sha256:" + uuid.uuid4().hex * 2,
        trigger=HarnessAgentVersionRuntime.Trigger.CREDENTIALS,
        credential_blob=_encode(
            CredentialSet(env=dict(env), files={one.alias: one for one in files})
        ),
    )


def _decoded(runtime):
    return credential_set(
        HarnessAgentVersionRuntime.no_workspace_objects.get(pk=runtime.pk)
    )


def _key(row_id):
    return ProviderCredentials._base_manager.get(pk=row_id).get_api_key()


def _save(client, agent, how="put", **fields):
    if how == "put":
        return client.put(
            f"{AGENTS}{agent.id}/edit/",
            {"agent_name": agent.agent_name, "agent_type": agent.agent_type, **fields},
            format="json",
        )
    return client.patch(OPERATIONS.format(agent.id), fields, format="json")


def _job(agent, organization):
    return {
        "mode": "chat",
        "spec": {"run_id": "run-x", "target": _build_target(agent)},
        "metadata": {"run_id": "run-x", "organization_id": str(organization.id)},
    }


# ---------------------------------------------------------------------------
# Clear on move: rows
# ---------------------------------------------------------------------------


def test_a_moved_key_cannot_come_back_through_an_older_version(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace)
    older, older_row = _version(agent, ARCHIVED)
    _, current_row = _version(agent, ACTIVE)
    older_set = _credential_set(agent, older, {"ALK_RUNNER_TARGET_API_KEY": SAVED_KEY})

    # The move carries a junk key; the saved key then rides back on a copy of
    # the older version, with its key sent masked.
    moved = _save(auth_client, agent, websocket_url=MOVED_URL, api_key=TYPED_KEY)
    copied = auth_client.post(
        f"{AGENTS}{agent.id}/versions/create/",
        {
            "commit_message": "From the older version",
            "source_version_id": str(older.id),
            "api_key": "********",
        },
        format="json",
    )

    assert moved.status_code == 200, moved.content
    assert copied.status_code == 201, copied.content
    agent.refresh_from_db()
    target = _build_target(agent)
    assert target["config"]["url"] == MOVED_URL
    for ref in target["secret_refs"].values():
        assert _key(ref["credential_id"]) != SAVED_KEY
    for version in AgentVersion.no_workspace_objects.filter(agent_definition=agent):
        _, secrets = connected_agent_connection(organization, version)
        assert SAVED_KEY not in secrets.values()
    assert _key(older_row.pk) == ""
    assert _key(current_row.pk) == TYPED_KEY
    assert _decoded(older_set).env == {}


def test_a_draft_above_the_active_version_loses_the_old_key(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace)
    _, active_row = _version(agent, ACTIVE)
    draft, draft_row = _version(agent, DRAFT)

    moved = _save(auth_client, agent, websocket_url=MOVED_URL, api_key=TYPED_KEY)

    assert moved.status_code == 200, moved.content
    # The save writes to the active version; a run reads the newest one.
    assert _key(active_row.pk) == TYPED_KEY
    assert _key(draft_row.pk) == ""
    agent.refresh_from_db()
    assert agent.latest_version == draft
    assert _build_target(agent)["secret_refs"] == {}


# ---------------------------------------------------------------------------
# Clear on move: harness credential sets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["ALK_RUNNER_TARGET_API_KEY", "API_KEY", "api_key"])
def test_a_move_takes_only_the_endpoint_key_out_of_a_credential_set(
    auth_client, organization, workspace, name
):
    agent = _agent(organization, workspace)
    version, row = _version(agent, ACTIVE)
    account_file = CredentialFile(
        alias="SERVICE_ACCOUNT_FILE",
        content=b'{"type": "service_account", "id": 7}\n',
        filename="account.json",
        content_type="application/json",
    )
    runtime = _credential_set(
        agent, version, {name: SAVED_KEY, "REGION": "eu-west-1"}, [account_file]
    )

    moved = _save(auth_client, agent, websocket_url=MOVED_URL, api_key=TYPED_KEY)

    assert moved.status_code == 200, moved.content
    kept = _decoded(runtime)
    assert kept.env == {"REGION": "eu-west-1"}
    assert kept.files == {"SERVICE_ACCOUNT_FILE": account_file}
    assert _key(row.pk) == TYPED_KEY


def test_a_move_is_refused_when_only_a_credential_set_holds_a_key(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace)
    version, _ = _version(agent, ACTIVE, key="")
    runtime = _credential_set(agent, version, {"ALK_RUNNER_TARGET_API_KEY": SAVED_KEY})

    refused = _save(auth_client, agent, websocket_url=MOVED_URL)

    assert refused.status_code == 400, refused.content
    agent.refresh_from_db()
    assert agent.websocket_url == SAVED_URL
    assert _decoded(runtime).env == {"ALK_RUNNER_TARGET_API_KEY": SAVED_KEY}


# ---------------------------------------------------------------------------
# A URL parsers may read differently is a move
# ---------------------------------------------------------------------------


AMBIGUOUS_URLS = [
    "https://elsewhere.example.test\\@chat.example.test/v1/chat/completions",
    "https://user:secret@chat.example.test/v1/chat/completions",
]


@pytest.mark.parametrize("how", ["put", "patch"])
@pytest.mark.parametrize("moved_url", AMBIGUOUS_URLS, ids=["backslash", "userinfo"])
def test_an_ambiguous_url_needs_the_key_typed_again(
    auth_client, organization, workspace, how, moved_url
):
    agent = _agent(organization, workspace)
    _, row = _version(agent, ACTIVE)

    refused = _save(auth_client, agent, how, websocket_url=moved_url)

    assert refused.status_code == 400, refused.content
    agent.refresh_from_db()
    assert agent.websocket_url == SAVED_URL
    assert _key(row.pk) == SAVED_KEY


@pytest.mark.parametrize("moved_url", AMBIGUOUS_URLS, ids=["backslash", "userinfo"])
def test_an_ambiguous_url_with_a_typed_key_clears_the_other_keys(
    auth_client, organization, workspace, moved_url
):
    agent = _agent(organization, workspace)
    _, active_row = _version(agent, ACTIVE)
    _, draft_row = _version(agent, DRAFT)

    moved = _save(auth_client, agent, websocket_url=moved_url, api_key=TYPED_KEY)

    assert moved.status_code == 200, moved.content
    assert _key(active_row.pk) == TYPED_KEY
    assert _key(draft_row.pk) == ""


# ---------------------------------------------------------------------------
# A run built before a move
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_a_run_built_before_a_move_does_not_send_the_key(organization, workspace):
    agent = _agent(organization, workspace)
    _version(agent, ACTIVE)
    job = _job(agent, organization)
    AgentDefinition.objects.filter(pk=agent.pk).update(websocket_url=MOVED_URL)

    with (
        patch.object(ProviderCredentials, "get_api_key", autospec=True) as decrypt,
        pytest.raises(ApplicationError) as refused,
    ):
        asyncio.run(_resolve_target_secret_env(job))

    assert refused.value.type == "target_endpoint_changed"
    assert refused.value.non_retryable
    message = str(refused.value)
    for text in (SAVED_KEY, "chat.example.test", "elsewhere.example.test"):
        assert text not in message
    decrypt.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_endpoint_stayed_gets_the_key(organization, workspace):
    # Control: a path change keeps the endpoint, so the key still goes.
    agent = _agent(organization, workspace)
    _version(agent, ACTIVE)
    job = _job(agent, organization)
    AgentDefinition.objects.filter(pk=agent.pk).update(
        websocket_url="https://chat.example.test/v2/chat/completions"
    )

    resolved = asyncio.run(_resolve_target_secret_env(job))

    assert resolved == {"ALK_RUNNER_TARGET_API_KEY": SAVED_KEY}


# ---------------------------------------------------------------------------
# Where the endpoint shows in sandbox logs
# ---------------------------------------------------------------------------


def test_sandbox_logs_show_an_endpoint_without_its_credentials():
    host = _resolve_host_from_parts(
        connector="http",
        config={"url": "https://user:secret@chat.example.test/v1?token=abc"},
    )

    assert host is not None
    assert host["label"] == "chat.example.test"
    for text in ("user", "secret", "abc"):
        assert text not in host["where"]
    assert host["where"].startswith("https://")


# ---------------------------------------------------------------------------
# A switch away from a voice provider clears every version's key
# ---------------------------------------------------------------------------


def test_a_switch_away_from_voice_clears_a_draft_above_the_active_version(
    auth_client, organization, workspace, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent = _voice_agent(organization, workspace)
    _, active_row = _version(agent, ACTIVE, key=VOICE_KEY)
    draft, draft_row = _version(agent, DRAFT, key=VOICE_KEY)

    switched = auth_client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"agent_name": agent.agent_name, "provider": "others", "agent_type": "text"},
        format="json",
    )

    assert switched.status_code == 200, switched.content
    assert _key(active_row.pk) == ""
    assert _key(draft_row.pk) == ""
    # The run reads the newest version: the draft has no voice key to send.
    AgentDefinition.objects.filter(pk=agent.pk).update(websocket_url=SAVED_URL)
    agent.refresh_from_db()
    assert agent.latest_version == draft
    credentials = _chat_target_credentials(agent)
    assert credentials is not None
    assert credentials.api_key == ""


def test_a_new_version_that_leaves_voice_clears_every_version_key(
    auth_client, organization, workspace, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent = _voice_agent(organization, workspace)
    _, active_row = _version(agent, ACTIVE, key=VOICE_KEY)
    _, draft_row = _version(agent, DRAFT, key=VOICE_KEY)

    created = auth_client.post(
        f"{AGENTS}{agent.id}/versions/create/",
        {"commit_message": "Text endpoint", "provider": "others", "agent_type": "text"},
        format="json",
    )

    assert created.status_code == 201, created.content
    assert _key(active_row.pk) == ""
    assert _key(draft_row.pk) == ""
    agent.refresh_from_db()
    newest = ProviderCredentials.objects.get(agent_version=agent.latest_version)
    assert newest.api_key == ""


# ---------------------------------------------------------------------------
# A voice provider's key never goes to the endpoint URL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["put", "patch"])
def test_a_voice_agent_changes_its_endpoint_url_and_keeps_its_key(
    auth_client, organization, workspace, how
):
    agent = _voice_agent(organization, workspace)
    _, active_row = _version(agent, ACTIVE, key=VOICE_KEY)
    _, draft_row = _version(agent, DRAFT, key=VOICE_KEY)

    saved = _save(auth_client, agent, how, websocket_url=MOVED_URL)

    assert saved.status_code == 200, saved.content
    agent.refresh_from_db()
    assert agent.websocket_url == MOVED_URL
    assert _key(active_row.pk) == VOICE_KEY
    assert _key(draft_row.pk) == VOICE_KEY


def test_a_switch_from_voice_that_also_moves_the_url_needs_the_key(
    auth_client, organization, workspace, settings
):
    # Control: the provider after the save decides, so this move is checked.
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent = _voice_agent(organization, workspace)
    _, row = _version(agent, ACTIVE, key=VOICE_KEY)

    refused = auth_client.put(
        f"{AGENTS}{agent.id}/edit/",
        {
            "agent_name": agent.agent_name,
            "provider": "others",
            "agent_type": "text",
            "websocket_url": MOVED_URL,
        },
        format="json",
    )

    assert refused.status_code == 400, refused.content
    agent.refresh_from_db()
    assert (agent.provider, agent.websocket_url) == ("vapi", None)
    assert _key(row.pk) == VOICE_KEY


# ---------------------------------------------------------------------------
# A move with the key sent empty goes on with no key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["put", "patch"])
def test_a_move_with_the_key_sent_empty_goes_on_with_no_key(
    auth_client, organization, workspace, how
):
    agent = _agent(organization, workspace)
    version, active_row = _version(agent, ACTIVE)
    _, draft_row = _version(agent, DRAFT)
    runtime = _credential_set(agent, version, {TARGET_KEY: SAVED_KEY})
    AgentDefinition.objects.filter(pk=agent.pk).update(api_key=SAVED_KEY)
    agent.refresh_from_db()

    moved = _save(auth_client, agent, how, websocket_url=MOVED_URL, api_key="")

    assert moved.status_code == 200, moved.content
    agent.refresh_from_db()
    assert agent.websocket_url == MOVED_URL
    assert not agent.api_key
    assert _key(active_row.pk) == ""
    assert _key(draft_row.pk) == ""
    assert _decoded(runtime).env == {}
    assert _build_target(agent)["secret_refs"] == {}


def test_an_empty_key_without_a_move_keeps_the_stored_key(
    auth_client, organization, workspace
):
    # Control: off a move, an empty key keeps its meaning.
    agent = _agent(organization, workspace)
    _, row = _version(agent, ACTIVE)

    saved = _save(auth_client, agent, websocket_url=SAVED_URL, api_key="")

    assert saved.status_code == 200, saved.content
    assert _key(row.pk) == SAVED_KEY


# ---------------------------------------------------------------------------
# With VOICE_CREDENTIAL_REENTRY_ENFORCED on
# ---------------------------------------------------------------------------


def test_with_reentry_enforced_a_move_takes_the_typed_key(
    auth_client, organization, workspace, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
    agent = _agent(organization, workspace)
    _, active_row = _version(agent, ACTIVE)
    _, draft_row = _version(agent, DRAFT)

    moved = _save(auth_client, agent, websocket_url=MOVED_URL, api_key=TYPED_KEY)

    assert moved.status_code == 200, moved.content
    agent.refresh_from_db()
    assert agent.websocket_url == MOVED_URL
    assert _key(active_row.pk) == TYPED_KEY
    assert _key(draft_row.pk) == ""


def test_with_reentry_enforced_a_move_with_the_key_sent_empty_clears_it(
    auth_client, organization, workspace, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
    agent = _agent(organization, workspace)
    _, row = _version(agent, ACTIVE)

    moved = _save(auth_client, agent, websocket_url=MOVED_URL, api_key="")

    assert moved.status_code == 200, moved.content
    agent.refresh_from_db()
    assert agent.websocket_url == MOVED_URL
    assert _key(row.pk) == ""


# ---------------------------------------------------------------------------
# A stored URL that can't be read
# ---------------------------------------------------------------------------


def test_an_unreadable_stored_url_needs_the_key_typed_not_a_server_error(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace)
    _, row = _version(agent, ACTIVE)
    AgentDefinition.objects.filter(pk=agent.pk).update(websocket_url=UNREADABLE_URL)
    agent.refresh_from_db()

    refused = _save(auth_client, agent, websocket_url=MOVED_URL)
    retyped = _save(auth_client, agent, websocket_url=MOVED_URL, api_key=TYPED_KEY)

    assert refused.status_code == 400, refused.content
    assert retyped.status_code == 200, retyped.content
    agent.refresh_from_db()
    assert agent.websocket_url == MOVED_URL
    assert _key(row.pk) == TYPED_KEY


# ---------------------------------------------------------------------------
# A harness build's own http target
# ---------------------------------------------------------------------------


def _resolve_for(version, job_url):
    job = HostedHarnessJob(
        organization=version.organization,
        workspace=version.workspace,
        payload={
            "agent": {
                "connector": "http",
                "mode": "connect_only",
                "config": {"url": job_url},
                "secret_refs": {TARGET_KEY: agent_version_secret_ref(TARGET_KEY)},
            }
        },
    )
    return PlatformSecretResolver().resolve(job, agent_version_id=version.id)


@pytest.mark.parametrize(
    "job_url",
    [MOVED_URL, "http://chat.example.test/v1/chat/completions"],
    ids=["another_endpoint", "plain_http"],
)
def test_a_build_aimed_elsewhere_gets_no_stored_endpoint_key(
    organization, workspace, job_url
):
    agent = _agent(organization, workspace)
    version, _ = _version(agent, ACTIVE)
    _credential_set(agent, version, {TARGET_KEY: SAVED_KEY})

    with pytest.raises(HostedHarnessError) as refused:
        _resolve_for(version, job_url)

    assert refused.value.code == "endpoint_key_refused"
    assert SAVED_KEY not in str(refused.value)
    assert "example.test" not in str(refused.value)


def test_a_build_aimed_at_the_agents_endpoint_gets_its_key(organization, workspace):
    # Control: the agent's own https endpoint receives its stored key.
    agent = _agent(organization, workspace)
    version, _ = _version(agent, ACTIVE)
    _credential_set(agent, version, {TARGET_KEY: SAVED_KEY})

    resolved = _resolve_for(version, SAVED_URL)

    assert resolved[TARGET_KEY] == SAVED_KEY
