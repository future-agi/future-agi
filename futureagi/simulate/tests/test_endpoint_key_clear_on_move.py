"""Moving an agent's endpoint clears every key stored for the old one.

A key typed in the moving save stays on the row and the definition that took it.
Every other stored key of the agent goes: on its version rows (drafts and older
versions included), its legacy row, its definition, and the endpoint key
entries of its harness credential sets. The same holds when the agent leaves a
voice provider, by an edit, a new version or a restore. A run built before a move
does not send the moved agent's key to the old endpoint, and a harness build sends
the key only to the agent's own endpoint; a version reaching another
endpoint carries none.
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
    create_agent_version,
    credential_set,
)
from simulate.services.harness_credentials import (
    agent_version_secret_ref,
    mint_secret_refs,
)
from simulate.services.harness_releases import connected_agent_connection
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import PlatformSecretResolver
from simulate.services.hosted_runner import _build_target, _chat_target_credentials
from simulate.services.sandbox_logs import _resolve_host_from_parts
from simulate.temporal.activities.hosted_runner import _resolve_target_secret_env
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
OPERATIONS = "/simulate/api/agent-definition-operations/{}/"
SAVED_URL = "https://chat.example.test/v1/chat/completions"
MOVED_URL = "https://elsewhere.example.test/v1/chat/completions"
WS_URL = "ws://chat.example.test/chat"
WSS_URL = "wss://chat.example.test/chat"
SAVED_KEY = "saved-endpoint-key"
VOICE_KEY = "saved-voice-key"
TYPED_KEY = "x"
UNREADABLE_URL = "https://[::1/v1/chat/completions"
OTHER_URL = "https://another.example.test/v1/chat/completions"
HTTP_URL = "http://agent.example.test:8000/chat"
TARGET_KEY = "ALK_RUNNER_TARGET_API_KEY"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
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


def _credential_set(agent, version, env, files=(), payload=None):
    return HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=agent.organization,
        workspace=agent.workspace,
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        source={},
        agent_payload=payload or {},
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
    # The save writes the new key to the active version and clears the draft
    # above it; an unpinned run reads the active version (with only the newly
    # typed key), and a run pinned to the draft carries no secret at all.
    assert _key(active_row.pk) == TYPED_KEY
    assert _key(draft_row.pk) == ""
    agent.refresh_from_db()
    draft = AgentVersion.objects.get(pk=draft.pk)
    assert agent.latest_version == draft
    active_target = _build_target(agent)
    assert active_target["config"]["url"] == MOVED_URL
    assert active_target["secret_refs"]["api_key"]["credential_id"] == str(
        active_row.pk
    )
    assert _build_target(agent, agent_version=draft)["secret_refs"] == {}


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
    # Active version holds no secret so the switch is allowed, while a draft
    # above it still holds a voice key that must be cleared.
    _, active_row = _version(agent, ACTIVE, key="")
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
    # Active version holds no secret so the switch is allowed, while a draft
    # above it still holds a voice key that must be cleared.
    _, active_row = _version(agent, ACTIVE, key="")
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
    ids=["another_endpoint", "another_scheme"],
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


def test_a_build_sends_the_key_to_an_http_endpoint_it_is_saved_for(
    organization, workspace
):
    # The key saved for an http:// endpoint is sent to that endpoint.
    agent = _agent(organization, workspace)
    AgentDefinition.objects.filter(pk=agent.pk).update(websocket_url=HTTP_URL)
    agent.refresh_from_db()
    version, _ = _version(agent, ACTIVE)
    _credential_set(
        agent, version, {TARGET_KEY: SAVED_KEY}, payload=_http_payload(HTTP_URL)
    )

    assert _resolve_for(version, HTTP_URL)[TARGET_KEY] == SAVED_KEY
    # Another host, port or scheme is another endpoint.
    for job_url in (
        "http://other.example.test:8000/chat",
        "http://agent.example.test:9000/chat",
        "https://agent.example.test:8000/chat",
    ):
        with pytest.raises(HostedHarnessError) as refused:
            _resolve_for(version, job_url)
        assert refused.value.code == "endpoint_key_refused"
        assert SAVED_KEY not in str(refused.value)


def _websocket_version(organization, workspace, url):
    agent = _agent(organization, workspace)
    agent.websocket_url = url
    agent.save(update_fields=["websocket_url"])
    version, _ = _version(agent, ACTIVE)
    _credential_set(agent, version, {TARGET_KEY: SAVED_KEY})
    return version


@pytest.mark.parametrize(
    "job_url",
    [WSS_URL, "WSS://chat.example.test/chat", f"  {WSS_URL} "],
    ids=["as_saved", "upper_case_scheme", "surrounding_spaces"],
)
def test_a_build_aimed_at_the_agents_wss_endpoint_gets_its_key(
    organization, workspace, job_url
):
    version = _websocket_version(organization, workspace, WSS_URL)

    resolved = _resolve_for(version, job_url)

    assert resolved[TARGET_KEY] == SAVED_KEY


@pytest.mark.parametrize(
    ("saved_url", "job_url"),
    [
        (WS_URL, WS_URL),
        (WSS_URL, "wss://elsewhere.example.test/chat"),
        (SAVED_URL, WSS_URL),
        (WSS_URL, SAVED_URL),
    ],
    ids=["plain_ws", "another_wss_endpoint", "https_to_wss", "wss_to_https"],
)
def test_a_websocket_build_gets_no_key_in_clear_text_or_elsewhere(
    organization, workspace, saved_url, job_url
):
    version = _websocket_version(organization, workspace, saved_url)

    with pytest.raises(HostedHarnessError) as refused:
        _resolve_for(version, job_url)

    assert refused.value.code == "endpoint_key_refused"
    assert SAVED_KEY not in str(refused.value)


# ---------------------------------------------------------------------------
# An agent a build made keeps its endpoint in its version's settings
# ---------------------------------------------------------------------------


def _http_payload(url):
    return {"connector": "http", "mode": "connect_only", "config": {"url": url}}


def _build_made_agent(organization, workspace):
    """An http agent a build made: no endpoint URL on the definition, the endpoint
    in its version's settings, the key in the version's credential set."""
    agent = AgentDefinition.objects.create(
        agent_name="Build agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="http",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(description="v", commit_message="v", status=ACTIVE)
    runtime = _credential_set(
        agent,
        version,
        {TARGET_KEY: SAVED_KEY, "REGION": "eu-west-1"},
        payload=_http_payload(SAVED_URL),
    )
    return agent, version, runtime


def test_a_build_made_agent_sends_its_key_only_to_its_versions_endpoint(
    organization, workspace
):
    _, version, _ = _build_made_agent(organization, workspace)

    with pytest.raises(HostedHarnessError) as refused:
        _resolve_for(version, MOVED_URL)

    assert refused.value.code == "endpoint_key_refused"
    assert SAVED_KEY not in str(refused.value)
    # Control: the version's own endpoint, on another path, gets the key.
    resolved = _resolve_for(version, "https://chat.example.test/v2/chat")
    assert resolved[TARGET_KEY] == SAVED_KEY


def test_a_build_needs_the_endpoint_the_key_is_bound_to(organization, workspace):
    # A voice agent's endpoint URL moves freely, so only the version's own
    # config.url, which its key was saved for, binds the key.
    agent = _voice_agent(organization, workspace)
    AgentDefinition.objects.filter(pk=agent.pk).update(websocket_url=OTHER_URL)
    agent.refresh_from_db()
    version = agent.create_version(description="v", commit_message="v", status=ACTIVE)
    _credential_set(
        agent, version, {TARGET_KEY: SAVED_KEY}, payload=_http_payload(SAVED_URL)
    )

    with pytest.raises(HostedHarnessError) as refused:
        _resolve_for(version, OTHER_URL)

    assert refused.value.code == "endpoint_key_refused"
    assert SAVED_KEY not in str(refused.value)
    # Control: the version's own endpoint gets the key, whatever the URL says.
    assert _resolve_for(version, SAVED_URL)[TARGET_KEY] == SAVED_KEY


@pytest.mark.parametrize(
    "job_url", [SAVED_URL, MOVED_URL], ids=["definition_endpoint", "version_endpoint"]
)
def test_a_build_needs_every_endpoint_the_key_is_bound_to(
    organization, workspace, job_url
):
    # The definition and the version name different endpoints: the key is sent to
    # neither, since it can't be told which one it was saved for.
    agent = _agent(organization, workspace)
    version, _ = _version(agent, ACTIVE)
    _credential_set(
        agent, version, {TARGET_KEY: SAVED_KEY}, payload=_http_payload(MOVED_URL)
    )

    with pytest.raises(HostedHarnessError) as refused:
        _resolve_for(version, job_url)

    assert refused.value.code == "endpoint_key_refused"


def _unpinned_job(environment, job_url, secret_refs):
    return HostedHarnessJob(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        payload={
            "agent": {
                "connector": "http",
                "mode": "connect_only",
                "config": {"url": job_url},
                "secret_refs": secret_refs,
            }
        },
    )


def test_a_voice_agents_endpoint_url_never_binds_a_stored_key(
    auth_client, organization, workspace
):
    # A Vapi agent's endpoint URL changes with no key typed and nothing cleared,
    # so it can't be where a stored key is bound, even for a version reached
    # through an http connector that names no endpoint of its own.
    agent = _voice_agent(organization, workspace)
    version, _ = _version(agent, ACTIVE, key=VOICE_KEY)
    _credential_set(
        agent, version, {TARGET_KEY: SAVED_KEY}, payload={"connector": "http"}
    )
    moved = _save(auth_client, agent, websocket_url=OTHER_URL)
    assert moved.status_code == 200, moved.content
    environment = _environment_job(organization, workspace, version)
    job = _unpinned_job(
        environment, OTHER_URL, {TARGET_KEY: agent_version_secret_ref(TARGET_KEY)}
    )

    with pytest.raises(HostedHarnessError) as refused:
        PlatformSecretResolver().resolve(job)

    assert refused.value.code == "endpoint_key_refused"
    assert SAVED_KEY not in str(refused.value)


@pytest.mark.parametrize(
    "websocket_url", ["", OTHER_URL], ids=["no_endpoint_url", "unbound_endpoint_url"]
)
def test_a_version_with_no_endpoint_sends_no_stored_endpoint_key(
    organization, workspace, websocket_url
):
    # A code agent's version names no endpoint, so its API_KEY is its own. Its
    # endpoint URL changes without clearing that key, so it binds nothing either.
    agent = AgentDefinition.objects.create(
        agent_name="Code agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
        websocket_url=websocket_url,
    )
    version = agent.create_version(description="v", commit_message="v", status=ACTIVE)
    _credential_set(
        agent, version, {"API_KEY": SAVED_KEY}, payload={"connector": "auto"}
    )
    job = HostedHarnessJob(
        organization=organization,
        workspace=workspace,
        payload={
            "agent": {
                "connector": "http",
                "mode": "connect_only",
                "config": {"url": OTHER_URL},
                "secret_refs": {"API_KEY": agent_version_secret_ref("API_KEY")},
            }
        },
    )

    with pytest.raises(HostedHarnessError) as refused:
        PlatformSecretResolver().resolve(job, agent_version_id=version.id)

    assert refused.value.code == "endpoint_key_refused"
    assert SAVED_KEY not in str(refused.value)


@pytest.mark.parametrize("job_url", [OTHER_URL, HTTP_URL], ids=["https", "http"])
def test_an_unpinned_jobs_own_vault_key_goes_to_the_jobs_endpoint(
    organization, workspace, job_url
):
    # The author's own secret, not a value read from the environment's version.
    agent = _agent(organization, workspace)
    version, _ = _version(agent, ACTIVE)
    environment = _environment_job(organization, workspace, version)
    own = mint_secret_refs(organization, {"API_KEY": "authors-own-value"})

    resolved = PlatformSecretResolver().resolve(
        _unpinned_job(environment, job_url, own)
    )

    assert resolved["API_KEY"] == "authors-own-value"
    # A plain ws URL does not get it.
    with pytest.raises(HostedHarnessError) as refused:
        PlatformSecretResolver().resolve(
            _unpinned_job(environment, "ws://another.example.test/v1", own)
        )
    assert refused.value.code == "endpoint_key_refused"


@pytest.mark.parametrize(
    ("job_url", "sent"),
    [
        (WSS_URL, True),
        ("WSS://chat.example.test/chat", True),
        (f"  {WSS_URL} ", True),
        (WS_URL, False),
        ("WS://chat.example.test/chat", False),
    ],
    ids=["wss", "upper_case_wss", "wss_with_spaces", "ws", "upper_case_ws"],
)
def test_a_key_bound_to_no_version_goes_only_over_wss(
    organization, workspace, job_url, sent
):
    agent = _agent(organization, workspace)
    version, _ = _version(agent, ACTIVE)
    environment = _environment_job(organization, workspace, version)
    own = mint_secret_refs(organization, {"API_KEY": "authors-own-value"})
    job = _unpinned_job(environment, job_url, own)

    if sent:
        assert PlatformSecretResolver().resolve(job)["API_KEY"] == "authors-own-value"
        return
    with pytest.raises(HostedHarnessError) as refused:
        PlatformSecretResolver().resolve(job)
    assert refused.value.code == "endpoint_key_refused"


@pytest.mark.parametrize(
    ("child_url", "carried"),
    [
        (MOVED_URL, False),
        ("", False),
        # Control: a path change keeps the endpoint, so the key is carried.
        ("https://chat.example.test/v2/chat/completions", True),
    ],
    ids=["another_endpoint", "no_endpoint", "same_endpoint"],
)
def test_a_child_version_on_another_endpoint_carries_no_endpoint_key(
    organization, workspace, child_url, carried
):
    agent, parent, _ = _build_made_agent(organization, workspace)

    child = create_agent_version(
        agent,
        parent=parent,
        env=None,
        agent_payload=_http_payload(child_url),
        trigger=HarnessAgentVersionRuntime.Trigger.AGENT_PAYLOAD,
    )

    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=child)
    kept = credential_set(runtime).env
    assert kept["REGION"] == "eu-west-1"
    assert (TARGET_KEY in kept) is carried


# ---------------------------------------------------------------------------
# A provider change to or from a non-voice provider clears every stored key
# ---------------------------------------------------------------------------


def _no_endpoint_key_anywhere(agent, organization, key, runtimes):
    agent.refresh_from_db()
    rows = ProviderCredentials._base_manager.filter(
        agent_version__agent_definition=agent
    )
    assert [row.api_key for row in rows if row.api_key] == []
    for runtime in runtimes:
        assert TARGET_KEY not in _decoded(runtime).env
    assert _build_target(agent)["secret_refs"] == {}
    _no_key_reaches(agent, organization, key)


def test_a_free_text_provider_detour_leaves_no_endpoint_key(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace)
    version, row = _version(agent, ACTIVE, key="")
    runtime = _credential_set(agent, version, {TARGET_KEY: SAVED_KEY})

    # Under "x" no reader serves the set, so only the provider before the save
    # (others) shows it holds a key; the move with an empty key must clear it.
    detour = _save(
        auth_client, agent, provider="x", websocket_url=OTHER_URL, api_key=""
    )

    assert detour.status_code == 200, detour.content
    assert TARGET_KEY not in _decoded(runtime).env
    assert _key(row.pk) == ""

    back = _save(auth_client, agent, provider="others")

    assert back.status_code == 200, back.content
    agent.refresh_from_db()
    assert (agent.provider, agent.websocket_url) == ("others", OTHER_URL)
    _no_endpoint_key_anywhere(agent, organization, SAVED_KEY, [runtime])


def test_an_agent_with_no_provider_becoming_a_chat_endpoint_keeps_no_key(
    auth_client, organization, workspace
):
    # A code agent (no provider) holds API_KEY for its own use, which survives
    # its URL save. Becoming an OpenAI-compatible chat endpoint is a provider
    # change from none, so that key never reaches the endpoint.
    agent = AgentDefinition.objects.create(
        agent_name="Code agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(description="v", commit_message="v", status=ACTIVE)
    runtime = _credential_set(
        agent, version, {"API_KEY": SAVED_KEY}, payload={"connector": "auto"}
    )

    url_saved = _save(auth_client, agent, websocket_url=OTHER_URL)
    assert url_saved.status_code == 200, url_saved.content
    assert _decoded(runtime).env == {"API_KEY": SAVED_KEY}

    became = _save(auth_client, agent, provider="others")

    assert became.status_code == 200, became.content
    agent.refresh_from_db()
    assert (agent.provider, agent.websocket_url) == ("others", OTHER_URL)
    assert "API_KEY" not in _decoded(runtime).env
    _no_key_reaches(agent, organization, SAVED_KEY)


def _free_text_agent_with_a_key(organization, workspace):
    """An agent once an OpenAI-compatible chat endpoint (its first version says
    so), now under a free-text provider, holding a key on its newest version."""
    agent = _agent(organization, workspace)
    chat_version, _ = _version(agent, ACTIVE, key="")
    AgentDefinition.objects.filter(pk=agent.pk).update(provider="x")
    agent.refresh_from_db()
    newest, row = _version(agent, ACTIVE)
    runtime = _credential_set(agent, newest, {TARGET_KEY: SAVED_KEY})
    return agent, chat_version, row, runtime


def test_a_move_counts_a_key_the_provider_after_the_save_would_send(
    auth_client, organization, workspace
):
    agent, _, row, runtime = _free_text_agent_with_a_key(organization, workspace)
    ProviderCredentials.objects.filter(pk=row.pk).update(api_key="")

    # Only the credential set holds a key, and only "others" serves it.
    refused = _save(auth_client, agent, provider="others", websocket_url=OTHER_URL)

    assert refused.status_code == 400, refused.content
    agent.refresh_from_db()
    assert (agent.provider, agent.websocket_url) == ("x", SAVED_URL)
    assert _decoded(runtime).env == {TARGET_KEY: SAVED_KEY}


def test_restoring_across_non_voice_providers_clears_keys(
    auth_client, organization, workspace
):
    agent, chat_version, row, runtime = _free_text_agent_with_a_key(
        organization, workspace
    )

    restored = _restore(auth_client, agent, chat_version)

    assert restored.status_code == 200, restored.content
    agent.refresh_from_db()
    assert agent.provider == "others"
    assert _key(row.pk) == ""
    _no_endpoint_key_anywhere(agent, organization, SAVED_KEY, [runtime])


def test_a_new_version_changing_a_non_voice_provider_clears_keys(
    auth_client, organization, workspace
):
    agent, _, row, runtime = _free_text_agent_with_a_key(organization, workspace)
    # Without a fresh key, switching a keyed non-voice provider is refused; with
    # only a credential set key (row cleared), the switch succeeds and clears it.
    refused = auth_client.post(
        f"{AGENTS}{agent.id}/versions/create/",
        {"commit_message": "Chat endpoint", "provider": "others"},
        format="json",
    )
    assert refused.status_code == 400, refused.content
    assert refused.json()["code"] == "credential_destination_changed"

    ProviderCredentials.objects.filter(pk=row.pk).update(api_key="")
    created = auth_client.post(
        f"{AGENTS}{agent.id}/versions/create/",
        {"commit_message": "Chat endpoint", "provider": "others"},
        format="json",
    )

    assert created.status_code == 201, created.content
    agent.refresh_from_db()
    assert agent.provider == "others"
    assert _key(row.pk) == ""
    _no_endpoint_key_anywhere(agent, organization, SAVED_KEY, [runtime])


# ---------------------------------------------------------------------------
# A credential set that can't be read stops a move and a clear
# ---------------------------------------------------------------------------

UNREADABLE_BLOB = "enc::not-a-readable-credential-set"
UNREADABLE_MESSAGE = (
    "This agent's stored credentials can't be read, so its endpoint can't be "
    "changed. Support can reset them."
)


def _unreadable_set(agent, version, payload=None):
    """A credential set ``credential_set`` can't decode, as during a key
    configuration incident."""
    runtime = _credential_set(agent, version, {}, payload=payload)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(pk=runtime.pk).update(
        credential_blob=UNREADABLE_BLOB
    )
    return runtime


def _blob(runtime):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(
        pk=runtime.pk
    ).credential_blob


@pytest.mark.parametrize(
    "key",
    [
        {},
        {"api_key": TYPED_KEY},
        {"api_key": ""},
    ],
    ids=["no_key", "typed_key", "empty_key"],
)
def test_a_move_is_refused_while_a_credential_set_cannot_be_read(
    auth_client, organization, workspace, key
):
    agent = _agent(organization, workspace)
    version, row = _version(agent, ACTIVE)
    runtime = _unreadable_set(agent, version)

    refused = _save(auth_client, agent, websocket_url=MOVED_URL, **key)

    assert refused.status_code == 400, refused.content
    assert refused.json()["code"] == "credentials_unreadable"
    assert UNREADABLE_MESSAGE in refused.content.decode()
    agent.refresh_from_db()
    assert agent.websocket_url == SAVED_URL
    assert _key(row.pk) == SAVED_KEY
    assert _blob(runtime) == UNREADABLE_BLOB


def test_leaving_voice_is_refused_while_a_credential_set_cannot_be_read(
    auth_client, organization, workspace, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent = _voice_agent(organization, workspace)
    version, row = _version(agent, ACTIVE, key="")
    runtime = _unreadable_set(agent, version)

    refused = auth_client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"agent_name": agent.agent_name, "provider": "others", "agent_type": "text"},
        format="json",
    )

    assert refused.status_code == 400, refused.content
    assert refused.json()["code"] == "credentials_unreadable"
    assert UNREADABLE_MESSAGE in refused.content.decode()
    agent.refresh_from_db()
    assert (agent.provider, agent.agent_type) == ("vapi", "voice")
    assert _key(row.pk) == ""
    assert _blob(runtime) == UNREADABLE_BLOB


@pytest.mark.parametrize("gone", ["deleted", "discarded"])
def test_an_unreadable_set_of_a_gone_version_does_not_block_a_move(
    auth_client, organization, workspace, gone
):
    agent = _agent(organization, workspace)
    old, _ = _version(agent, ARCHIVED, key="")
    runtime = _unreadable_set(agent, old)
    if gone == "deleted":
        AgentVersion.no_workspace_objects.filter(pk=old.pk).update(deleted=True)
    else:
        HarnessAgentVersionRuntime.no_workspace_objects.filter(pk=runtime.pk).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
        )
    _, row = _version(agent, ACTIVE)

    moved = _save(auth_client, agent, websocket_url=MOVED_URL, api_key=TYPED_KEY)

    assert moved.status_code == 200, moved.content
    agent.refresh_from_db()
    assert agent.websocket_url == MOVED_URL
    assert _key(row.pk) == TYPED_KEY
    stored = HarnessAgentVersionRuntime._base_manager.get(pk=runtime.pk)
    assert stored.credential_blob == UNREADABLE_BLOB


@pytest.mark.parametrize("gone", ["deleted", "discarded"])
def test_a_readable_set_of_a_gone_version_still_loses_its_endpoint_key(
    auth_client, organization, workspace, gone
):
    # A gone version's set may still be copied, so a move strips it like any other.
    agent = _agent(organization, workspace)
    old, _ = _version(agent, ARCHIVED, key="")
    runtime = _credential_set(agent, old, {TARGET_KEY: SAVED_KEY, "REGION": "eu"})
    if gone == "deleted":
        AgentVersion.no_workspace_objects.filter(pk=old.pk).update(deleted=True)
    else:
        HarnessAgentVersionRuntime.no_workspace_objects.filter(pk=runtime.pk).update(
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
        )
    _version(agent, ACTIVE)

    moved = _save(auth_client, agent, websocket_url=MOVED_URL, api_key=TYPED_KEY)

    assert moved.status_code == 200, moved.content
    assert _decoded(runtime).env == {"REGION": "eu"}


# ---------------------------------------------------------------------------
# Only a credential set a reader may send to the endpoint is counted or cleared
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", [{}, {"api_key": TYPED_KEY}], ids=["no_key", "typed"])
def test_a_code_agents_own_api_key_survives_an_endpoint_move(
    auth_client, organization, workspace, key
):
    agent = AgentDefinition.objects.create(
        agent_name="Code agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
        websocket_url=SAVED_URL,
    )
    version = agent.create_version(description="v", commit_message="v", status=ACTIVE)
    runtime = _credential_set(
        agent,
        version,
        {"API_KEY": "code-agent-own-value", "REGION": "eu-west-1"},
        payload={"connector": "auto"},
    )

    moved = _save(auth_client, agent, websocket_url=MOVED_URL, **key)

    assert moved.status_code == 200, moved.content
    agent.refresh_from_db()
    assert agent.websocket_url == MOVED_URL
    assert _decoded(runtime).env == {
        "API_KEY": "code-agent-own-value",
        "REGION": "eu-west-1",
    }


# ---------------------------------------------------------------------------
# Endpoint comparisons a parser may read two ways
# ---------------------------------------------------------------------------


def test_urls_naming_no_host_are_never_the_same_endpoint():
    from simulate.services.agent_definition import same_endpoint

    assert not same_endpoint("https:///one", "https://:443/two")
    assert not same_endpoint("https:///one", SAVED_URL)
    # Control: the same origin on another path still is.
    assert same_endpoint(SAVED_URL, "https://chat.example.test:443/other")


BACKSLASH_URL = "https://other.example.test\\@saved-host.example.test/socket"


@pytest.mark.parametrize(
    "incoming",
    [
        {"websocket_url": f"{BACKSLASH_URL}?token=********"},
        {
            "websocket_url": BACKSLASH_URL,
            "websocket_headers": {"Authorization": "********"},
        },
    ],
    ids=["query", "headers"],
)
def test_a_backslash_url_does_not_take_back_masked_values(incoming):
    from simulate.services.agent_definition import (
        CredentialsNeedReentry,
        merge_websocket_secrets,
    )

    stored = "https://saved-host.example.test/socket?token=url-secret"
    stored_headers = {"Authorization": "Bearer header-secret"}

    with pytest.raises(CredentialsNeedReentry) as refused:
        merge_websocket_secrets(incoming, stored, stored_headers)

    assert "url-secret" not in str(refused.value)
    assert "header-secret" not in str(refused.value)


# ---------------------------------------------------------------------------
# A build pinned to no version takes its environment's
# ---------------------------------------------------------------------------


def _environment_job(organization, workspace, version):
    from datetime import timedelta

    from django.utils import timezone

    return HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        agent_version=version,
    )


@pytest.mark.parametrize(
    ("job_url", "refused"),
    [
        (MOVED_URL, True),
        # Control: the agent's own endpoint gets the key.
        (SAVED_URL, False),
    ],
    ids=["another_endpoint", "own_endpoint"],
)
def test_an_unpinned_build_checks_its_environments_version_endpoint(
    organization, workspace, job_url, refused
):
    agent = _agent(organization, workspace)
    version, _ = _version(agent, ACTIVE)
    _credential_set(agent, version, {TARGET_KEY: SAVED_KEY})
    environment = _environment_job(organization, workspace, version)
    job = HostedHarnessJob(
        organization=organization,
        workspace=workspace,
        environment=environment,
        payload={
            "agent": {
                "connector": "http",
                "mode": "connect_only",
                "config": {"url": job_url},
                "secret_refs": {TARGET_KEY: agent_version_secret_ref(TARGET_KEY)},
            }
        },
    )
    assert job.agent_version_id is None

    if refused:
        with pytest.raises(HostedHarnessError) as error:
            PlatformSecretResolver().resolve(job)
        assert error.value.code == "endpoint_key_refused"
        assert SAVED_KEY not in str(error.value)
    else:
        assert PlatformSecretResolver().resolve(job)[TARGET_KEY] == SAVED_KEY


# ---------------------------------------------------------------------------
# A restore that leaves a voice provider clears every stored key
# ---------------------------------------------------------------------------


def _restore(client, agent, version):
    return client.post(
        f"{AGENTS}{agent.id}/versions/{version.id}/restore/", {}, format="json"
    )


def _no_key_reaches(agent, organization, key):
    """Neither the built chat target nor an adaptation of any version sends ``key``."""
    agent.refresh_from_db()
    target = _build_target(agent)
    assert target["config"]["url"] == agent.websocket_url
    for ref in target["secret_refs"].values():
        assert _key(ref["credential_id"]) != key
    for version in AgentVersion.no_workspace_objects.filter(agent_definition=agent):
        _, secrets = connected_agent_connection(organization, version)
        assert key not in secrets.values()


def test_restoring_a_chat_version_after_a_voice_one_sends_no_voice_key(
    auth_client, organization, workspace, settings
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent = _agent(organization, workspace)
    chat_version, _ = _version(agent, ACTIVE, key="")
    # The agent becomes a Vapi agent holding the owner's key.
    AgentDefinition.objects.filter(pk=agent.pk).update(
        provider="vapi",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        assistant_id="assistant-a",
    )
    agent.refresh_from_db()
    voice_version, voice_row = _version(agent, ACTIVE, key=VOICE_KEY)
    # A Vapi agent's endpoint URL changes freely: its key goes to Vapi.
    moved = _save(auth_client, agent, websocket_url=OTHER_URL)
    assert moved.status_code == 200, moved.content

    restored = _restore(auth_client, agent, chat_version)

    assert restored.status_code == 200, restored.content
    agent.refresh_from_db()
    assert (agent.provider, agent.agent_type) == ("others", "text")
    assert agent.websocket_url == OTHER_URL
    assert agent.latest_version == voice_version
    assert _key(voice_row.pk) == ""
    assert _build_target(agent)["secret_refs"] == {}
    _no_key_reaches(agent, organization, VOICE_KEY)


def test_restoring_a_code_version_with_skills_copies_no_endpoint_key(
    auth_client, organization, workspace, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
    agent = AgentDefinition.objects.create(
        agent_name="Code chat agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    first = _connect(agent)
    with patch(NUDGE):
        _preflight(first)
    first.refresh_from_db()
    # The first version reached a chat endpoint and stored its key.
    snapshot = {**(first.configuration_snapshot or {}), "provider": "others"}
    AgentVersion.no_workspace_objects.filter(pk=first.pk).update(
        configuration_snapshot=snapshot
    )
    ProviderCredentials.objects.create(
        agent_version=first, provider_type="vapi", api_key=SAVED_KEY
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=first)
    runtime.credential_blob = _encode(CredentialSet(env={TARGET_KEY: SAVED_KEY}))
    runtime.save(update_fields=["credential_blob", "updated_at"])
    # Then a voice period, in which the endpoint URL moved.
    AgentDefinition.objects.filter(pk=agent.pk).update(
        provider="vapi", websocket_url=OTHER_URL
    )

    restored = _restore(auth_client, agent, first)

    assert restored.status_code == 200, restored.content
    copy = AgentVersion.objects.get(id=restored.json()["version"]["id"])
    assert copy.pk != first.pk
    agent.refresh_from_db()
    assert agent.provider == "others"
    copied_row = ProviderCredentials.objects.filter(agent_version=copy).first()
    assert copied_row is None or copied_row.api_key == ""
    copied_set = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=copy)
    assert TARGET_KEY not in credential_set(copied_set).env
    _no_key_reaches(agent, organization, SAVED_KEY)


@pytest.mark.parametrize("how", ["connector", "source"])
def test_sandbox_logs_show_a_livekit_url_without_its_credentials(how):
    url = "wss://user:secret@lk.example.test/room?token=abc"
    if how == "connector":
        host = _resolve_host_from_parts(
            connector="livekit", config={"livekit_url": url}
        )
    else:
        host = _resolve_host_from_parts(
            source_kind="livekit", config={"livekit_url": url}
        )

    assert host is not None
    for text in ("user", "secret", "abc"):
        assert text not in host["where"]
    assert "lk.example.test" in host["where"]
