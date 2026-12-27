from unittest.mock import Mock, patch

import jwt
import pytest

from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from simulate.models import AgentDefinition, AgentVersion, RunTest
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_definition import (
    MASKED_VALUE,
    mask_websocket_url,
    merge_websocket_secrets,
    moves_endpoint,
    sync_provider_credentials,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from tfc.utils.ssrf_guard import SsrfResponse

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
VALIDATE = "/simulate/api/livekit/validate-credentials/"
HEADERS = {"Authorization": "Bearer ws-secret-token", "X-Team": "support"}
SOCKET_URL = "https://agent.example.com/socket?token=url-secret&region=us"
STORED_LIVEKIT_URL = "wss://stored.livekit.example"
CHAT_URL = "https://agent.example.com/v1/chat"
MOVED_CHAT_URL = "https://someone-else.example/v1/chat"
CHAT_KEY = "stored-chat-key"


@pytest.fixture
def socket_agent(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Socket agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
        websocket_url=SOCKET_URL,
        websocket_headers=HEADERS,
    )
    agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    return agent


@pytest.fixture
def livekit_agent(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="LiveKit agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        provider="livekit",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    sync_provider_credentials(
        version,
        ProviderCredentialsInput(
            provider="livekit",
            livekit_url=STORED_LIVEKIT_URL,
            livekit_api_key="APIstoredkey123",
            livekit_api_secret="stored-secret-value-32-characters",
            livekit_agent_name="support",
            provider_was_provided=True,
        ),
    )
    return agent


@pytest.fixture
def chat_agent(organization, workspace):
    """A chat endpoint agent whose key is on its version's provider row."""
    agent = AgentDefinition.objects.create(
        agent_name="Chat agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        provider="others",
        organization=organization,
        workspace=workspace,
        languages=["en"],
        websocket_url=CHAT_URL,
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    ProviderCredentials.objects.create(
        agent_version=version, provider_type="vapi", api_key=CHAT_KEY
    )
    return agent


def _leaks(body):
    text = str(body)
    return "ws-secret-token" in text or "url-secret" in text


@pytest.mark.parametrize("client_for", [_viewer_client, _member_client])
def test_agent_reads_name_the_headers_without_their_values(
    organization, workspace, socket_agent, client_for
):
    client = client_for(organization, workspace)

    listed = client.get(AGENTS)
    detail = client.get(f"{AGENTS}{socket_agent.id}/")

    assert listed.status_code == 200, listed.content
    assert detail.status_code == 200, detail.content
    assert not _leaks(listed.json())
    assert not _leaks(detail.json())
    assert "Authorization" in str(detail.json())


@pytest.mark.parametrize("client_for", [_viewer_client, _member_client])
def test_version_reads_mask_the_secrets_in_the_url(
    organization, workspace, socket_agent, client_for
):
    first = AgentVersion.objects.get(agent_definition=socket_agent)
    socket_agent.websocket_url = "https://user:url-secret@agent.example.com/socket"
    socket_agent.save(update_fields=["websocket_url"])
    second = socket_agent.create_version(
        description="v2",
        commit_message="v2",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    run_test = RunTest.objects.create(
        name="Socket test",
        agent_definition=socket_agent,
        agent_version=first,
        organization=organization,
        workspace=workspace,
    )
    client = client_for(organization, workspace)
    versions = f"{AGENTS}{socket_agent.id}/versions/"
    detail = f"{versions}{first.id}/"
    diff = f"{versions}diff/?base_version_id={first.id}&target_version_id={second.id}"

    shown = {}
    for path in (
        versions,
        detail,
        f"{versions}{second.id}/",
        diff,
        f"{versions}changelog/",
        f"/simulate/run-tests/{run_test.id}/",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.content)
        assert not _leaks(response.json()), path
        shown[path] = str(response.json())

    masked = mask_websocket_url(SOCKET_URL)
    assert masked in shown[detail]
    assert masked in shown[diff]
    first.refresh_from_db()
    assert first.configuration_snapshot["websocket_url"] == SOCKET_URL


def test_saving_the_masked_values_back_keeps_the_stored_ones(
    organization, workspace, socket_agent
):
    response = _member_client(organization, workspace).put(
        f"{AGENTS}{socket_agent.id}/edit/",
        {
            "agent_name": "Socket agent",
            "agent_type": "text",
            "websocket_url": mask_websocket_url(SOCKET_URL),
            "websocket_headers": {
                "Authorization": MASKED_VALUE,
                "X-Team": MASKED_VALUE,
                "X-New": "new-value",
            },
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    socket_agent.refresh_from_db()
    assert socket_agent.websocket_url == SOCKET_URL
    assert socket_agent.websocket_headers == {**HEADERS, "X-New": "new-value"}


def _fake_livekit_fetch() -> Mock:
    """A LiveKit server behind the pinned fetch: every request answers 200 with
    ``{}``, and the mock records each request's URL and headers."""

    def answer(url: str, **kwargs: object) -> SsrfResponse:
        return SsrfResponse(200, {}, b"{}", url)

    return Mock(side_effect=answer)


def _first_request(livekit_fetch):
    """The URL and the API key of the first request sent to LiveKit."""
    call = livekit_fetch.call_args_list[0]
    token = call.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, options={"verify_signature": False})
    return call.args[0], claims["iss"]


def _check_masked_credentials(organization, workspace, livekit_agent, url):
    fetch = _fake_livekit_fetch()
    # The view's own pinned fetch is the only way out; the .example hosts do
    # not resolve, and address checks are tested elsewhere.
    with patch("simulate.views.livekit_api.safe_fetch", fetch):
        response = _member_client(organization, workspace).post(
            VALIDATE,
            {
                "livekit_url": url,
                "api_key": MASKED_VALUE,
                "api_secret": MASKED_VALUE,
                "agent_definition_id": str(livekit_agent.id),
            },
            format="json",
        )
    return response, fetch


def test_stored_livekit_credentials_go_only_to_the_stored_server(
    organization, workspace, livekit_agent
):
    response, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, STORED_LIVEKIT_URL
    )

    assert response.status_code == 200, response.content
    url, api_key = _first_request(fetch)
    stored_base = STORED_LIVEKIT_URL.replace("wss://", "https://")
    assert url.startswith(f"{stored_base}/twirp/")
    assert api_key == "APIstoredkey123"


def test_a_check_against_a_new_server_needs_the_key_and_secret_again(
    organization, workspace, livekit_agent
):
    response, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, "wss://someone-else.example"
    )

    assert response.status_code == 400, response.content
    assert "API key and secret again" in str(response.data)
    fetch.assert_not_called()


def _edit(client, agent, **fields):
    return client.put(
        f"{AGENTS}{agent.id}/edit/",
        {"agent_name": agent.agent_name, "agent_type": agent.agent_type, **fields},
        format="json",
    )


def test_masked_headers_are_not_sent_to_a_new_host(
    organization, workspace, socket_agent
):
    response = _edit(
        _member_client(organization, workspace),
        socket_agent,
        websocket_url="https://someone-else.example/ws",
        websocket_headers={"Authorization": MASKED_VALUE},
    )

    assert response.status_code == 400, response.content
    assert "header values again" in str(response.data)
    socket_agent.refresh_from_db()
    assert socket_agent.websocket_url == SOCKET_URL
    assert socket_agent.websocket_headers == HEADERS


def test_a_masked_url_token_is_not_sent_to_a_new_host(
    organization, workspace, socket_agent
):
    response = _edit(
        _member_client(organization, workspace),
        socket_agent,
        websocket_url="https://someone-else.example/socket?token=********",
    )

    assert response.status_code == 400, response.content
    socket_agent.refresh_from_db()
    assert socket_agent.websocket_url == SOCKET_URL


def test_editing_one_url_parameter_keeps_the_masked_token(
    organization, workspace, socket_agent
):
    response = _edit(
        _member_client(organization, workspace),
        socket_agent,
        websocket_url="https://agent.example.com/socket?token=********&region=eu",
    )

    assert response.status_code == 200, response.content
    socket_agent.refresh_from_db()
    assert socket_agent.websocket_url == (
        "https://agent.example.com/socket?token=url-secret&region=eu"
    )


def test_repeated_masked_url_values_each_keep_their_own_stored_value(
    organization, workspace, socket_agent
):
    AgentDefinition.objects.filter(id=socket_agent.id).update(
        websocket_url="https://agent.example.com/socket?k=first&k=second"
    )

    response = _edit(
        _member_client(organization, workspace),
        socket_agent,
        websocket_url=f"https://agent.example.com/socket?k={MASKED_VALUE}&k={MASKED_VALUE}",
    )

    assert response.status_code == 200, response.content
    socket_agent.refresh_from_db()
    assert socket_agent.websocket_url == (
        "https://agent.example.com/socket?k=first&k=second"
    )


@pytest.mark.parametrize(
    "query",
    ["url-secret", "dXJsLXNlY3JldA==", "region=us&url-secret", "region=us&note="],
)
def test_a_query_with_a_nameless_value_is_masked_whole_and_kept_on_save(
    organization, workspace, socket_agent, query
):
    stored = f"https://agent.example.com/socket?{query}"
    AgentDefinition.objects.filter(id=socket_agent.id).update(websocket_url=stored)
    client = _member_client(organization, workspace)
    masked = mask_websocket_url(stored)

    assert masked == f"https://agent.example.com/socket?{MASKED_VALUE}"
    for sent, kept in (
        (masked, stored),
        (f"{masked}&team=support", f"{stored}&team=support"),
    ):
        response = _edit(client, socket_agent, websocket_url=sent)
        assert response.status_code == 200, response.content
        socket_agent.refresh_from_db()
        assert socket_agent.websocket_url == kept


def test_a_new_host_needs_the_saved_headers_sent_again_or_cleared(
    organization, workspace, socket_agent
):
    client = _member_client(organization, workspace)

    refused = _edit(
        client, socket_agent, websocket_url="https://someone-else.example/ws"
    )

    assert refused.status_code == 400, refused.content
    assert "header values again, or clear them" in str(refused.data)
    socket_agent.refresh_from_db()
    assert (socket_agent.websocket_url, socket_agent.websocket_headers) == (
        SOCKET_URL,
        HEADERS,
    )

    cleared = _edit(
        client,
        socket_agent,
        websocket_url="https://someone-else.example/ws",
        websocket_headers={},
    )

    assert cleared.status_code == 200, cleared.content
    socket_agent.refresh_from_db()
    assert (socket_agent.websocket_url, socket_agent.websocket_headers) == (
        "https://someone-else.example/ws",
        {},
    )


def _chat_state(agent):
    stored = AgentDefinition.objects.get(pk=agent.pk)
    return stored.websocket_url, stored.active_version.credentials.get_api_key()


@pytest.mark.parametrize(
    "url",
    [
        MOVED_CHAT_URL,
        "http://agent.example.com/v1/chat",
        "https://agent.example.com:8443/v1/chat",
    ],
    ids=["host", "scheme", "port"],
)
@pytest.mark.parametrize(
    "resent",
    [{}, {"api_key": MASKED_VALUE}, {"api_key": ""}],
    ids=["omitted", "masked", "blank"],
)
def test_a_moved_chat_endpoint_needs_its_key_again(
    organization, workspace, chat_agent, url, resent
):
    response = _edit(
        _member_client(organization, workspace),
        chat_agent,
        websocket_url=url,
        **resent,
    )

    assert response.status_code == 400, response.content
    assert "Enter the API key again" in str(response.data)
    assert _chat_state(chat_agent) == (CHAT_URL, CHAT_KEY)


def test_the_operations_endpoint_asks_for_a_moved_chat_key_too(
    organization, workspace, chat_agent
):
    response = _member_client(organization, workspace).patch(
        f"/simulate/api/agent-definition-operations/{chat_agent.id}/",
        {"websocket_url": MOVED_CHAT_URL},
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "Enter the API key again" in response.content.decode()
    assert _chat_state(chat_agent) == (CHAT_URL, CHAT_KEY)


def test_a_chat_key_on_the_agent_itself_is_asked_for_again_too(
    organization, workspace, chat_agent
):
    ProviderCredentials.objects.filter(
        agent_version__agent_definition=chat_agent
    ).update(api_key="")
    AgentDefinition.objects.filter(pk=chat_agent.pk).update(api_key=CHAT_KEY)

    response = _edit(
        _member_client(organization, workspace),
        chat_agent,
        websocket_url=MOVED_CHAT_URL,
    )

    assert response.status_code == 400, response.content
    assert _chat_state(chat_agent)[0] == CHAT_URL


def test_clearing_the_chat_url_first_does_not_carry_its_key_to_a_new_one(
    organization, workspace, chat_agent
):
    client = _member_client(organization, workspace)

    cleared = _edit(client, chat_agent, websocket_url="")
    moved = _edit(client, chat_agent, websocket_url=MOVED_CHAT_URL)

    assert cleared.status_code == 200, cleared.content
    assert moved.status_code == 400, moved.content
    assert _chat_state(chat_agent) == ("", CHAT_KEY)


@pytest.mark.parametrize("enforced", [False, True])
def test_a_chat_endpoint_moves_with_a_key_typed_in_the_same_save(
    organization, workspace, chat_agent, settings, enforced
):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced

    response = _edit(
        _member_client(organization, workspace),
        chat_agent,
        websocket_url=MOVED_CHAT_URL,
        api_key="new-chat-key",
    )

    assert response.status_code == 200, response.content
    assert _chat_state(chat_agent) == (MOVED_CHAT_URL, "new-chat-key")


@pytest.mark.parametrize(
    "url",
    [
        "https://agent.example.com/v2/chat?team=support",
        "https://agent.example.com:443/v1/chat",
    ],
    ids=["path_and_query", "default_port_written_out"],
)
def test_the_same_host_keeps_the_chat_key(organization, workspace, chat_agent, url):
    response = _edit(
        _member_client(organization, workspace), chat_agent, websocket_url=url
    )

    assert response.status_code == 200, response.content
    assert _chat_state(chat_agent) == (url, CHAT_KEY)


def test_a_voice_agent_sets_its_url_without_its_provider_key(
    organization, workspace, livekit_agent
):
    # Its key goes to its own server, never to this URL.
    response = _edit(
        _member_client(organization, workspace),
        livekit_agent,
        websocket_url=MOVED_CHAT_URL,
    )

    assert response.status_code == 200, response.content
    assert _chat_state(livekit_agent) == (MOVED_CHAT_URL, "APIstoredkey123")


def test_a_url_clients_read_differently_counts_as_a_move():
    assert moves_endpoint(CHAT_URL, r"https://someone-else.example\@agent.example.com/")


def test_a_stored_url_with_an_invalid_port_still_takes_back_its_masked_value():
    stored = "https://agent.example.com:99999/socket?token=url-secret"

    merged = merge_websocket_secrets(
        {
            "websocket_url": f"https://agent.example.com:99999/socket?token={MASKED_VALUE}"
        },
        stored,
        None,
    )

    assert merged == {"websocket_url": stored}


def test_a_masked_save_takes_the_values_another_save_wrote_meanwhile(
    organization, workspace, socket_agent
):
    from simulate.views import agent_definition as views

    fresher = "https://agent.example.com/socket?token=rotated-secret&region=us"
    written = []
    lock = views.lock_request_agent

    # The other save lands after this request is validated and before it locks
    # the agent; the merge must read the stored values under that lock.
    def a_save_lands_meanwhile(*args, **kwargs):
        if not written:
            written.append(fresher)
            AgentDefinition.objects.filter(id=socket_agent.id).update(
                websocket_url=fresher
            )
        return lock(*args, **kwargs)

    with patch(
        "simulate.views.agent_definition.lock_request_agent",
        side_effect=a_save_lands_meanwhile,
    ):
        response = _edit(
            _member_client(organization, workspace),
            socket_agent,
            api_key=MASKED_VALUE,
            websocket_url=f"https://agent.example.com/socket?token={MASKED_VALUE}&region=us",
        )

    assert response.status_code == 200, response.content
    assert written
    socket_agent.refresh_from_db()
    assert socket_agent.websocket_url == fresher


def test_the_operations_endpoint_keeps_masked_headers_too(
    organization, workspace, socket_agent
):
    response = _member_client(organization, workspace).patch(
        f"/simulate/api/agent-definition-operations/{socket_agent.id}/",
        {"websocket_headers": {"Authorization": MASKED_VALUE, "X-Team": "sales"}},
        format="json",
    )

    assert response.status_code == 200, response.content
    socket_agent.refresh_from_db()
    assert socket_agent.websocket_headers == {
        "Authorization": "Bearer ws-secret-token",
        "X-Team": "sales",
    }


def test_a_new_livekit_server_needs_the_key_and_secret_again(
    organization, workspace, livekit_agent
):
    client = _member_client(organization, workspace)
    moved = {
        "provider": "livekit",
        "livekit_url": "wss://someone-else.example",
        "livekit_agent_name": "support",
    }

    refused = _edit(
        client,
        livekit_agent,
        **moved,
        livekit_api_key=MASKED_VALUE,
        livekit_api_secret=MASKED_VALUE,
    )
    retyped = _edit(
        client,
        livekit_agent,
        **moved,
        livekit_api_key="APInewkey456",
        livekit_api_secret="new-secret-value-32-characters!!",
    )

    assert refused.status_code == 400, refused.content
    assert "API key and secret again" in str(refused.data)
    assert retyped.status_code == 200, retyped.content
    creds = livekit_agent.active_version.credentials
    creds.refresh_from_db()
    assert creds.server_url == "wss://someone-else.example"
    assert creds.get_api_key() == "APInewkey456"


def test_another_organizations_agent_lends_no_credentials(
    organization, workspace, livekit_agent
):
    from accounts.models.organization import Organization

    stranger_org = Organization.objects.create(name="Elsewhere")
    AgentDefinition.objects.filter(id=livekit_agent.id).update(
        organization=stranger_org
    )

    _, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, "wss://someone-else.example"
    )

    _url, api_key = _first_request(fetch)
    assert api_key == MASKED_VALUE
    token = fetch.call_args_list[0].kwargs["headers"]["Authorization"]
    # The token is signed with the masked secret, not a stored one.
    jwt.decode(token.removeprefix("Bearer "), MASKED_VALUE, algorithms=["HS256"])


def test_a_new_version_on_a_new_server_needs_the_key_and_secret_again(
    organization, workspace, livekit_agent
):
    response = _member_client(organization, workspace).post(
        f"{AGENTS}{livekit_agent.id}/versions/create/",
        {
            "commit_message": "Move the agent",
            "provider": "livekit",
            "livekit_url": "wss://someone-else.example",
            "livekit_api_key": MASKED_VALUE,
            "livekit_api_secret": MASKED_VALUE,
            "livekit_agent_name": "support",
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "API key and secret again" in str(response.data)
    assert AgentVersion.objects.filter(agent_definition=livekit_agent).count() == 1
    creds = livekit_agent.active_version.credentials
    assert creds.server_url == STORED_LIVEKIT_URL


@pytest.mark.parametrize("alias", ["AWS_SHARED_CREDENTIALS_FILE", "LIVEKIT_API_KEY"])
def test_non_google_credential_file_accepted_and_encrypted(
    organization, workspace, settings, alias
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from simulate.models import HostedHarnessSecret
    from simulate.services.harness_agent_versions import staged_credential_files

    settings.HARNESS_PROVIDER = "hosted"
    secret_content = b"private credential file\x00\xff"
    response = _member_client(organization, workspace).post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "environment_name": alias,
            "file": SimpleUploadedFile("credentials", secret_content),
        },
        format="multipart",
    )
    assert response.status_code == 201
    assert secret_content not in response.content
    result = response.json()
    assert result["environment_name"] == alias
    row = HostedHarnessSecret.no_workspace_objects.get(name=result["secret_ref"]["key"])
    assert "private credential file" not in row.encrypted_value
    files = staged_credential_files(
        organization, [result["secret_ref"]], workspace=workspace
    )
    assert len(files) == 1
    assert files[0].alias == alias
    assert files[0].content == secret_content

    from simulate.services.harness_agent_versions import _resolve_refs

    secret_set, provider_secrets = _resolve_refs(
        organization, {alias: result["secret_ref"]}, (), workspace=workspace
    )
    assert alias in secret_set.files
    assert alias not in provider_secrets


def test_generic_credential_file_mounts_with_private_permissions():
    from simulate.services.harness_agent_versions import (
        CredentialFile,
        CredentialSet,
        _flat_values,
    )
    from simulate.services.hosted_harness_gateway import mount_credential_files
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    secret_content = b"private credential file\x00\xff"
    secret_values = _flat_values(
        CredentialSet(
            files={
                "CUSTOM_CREDENTIALS": CredentialFile(
                    alias="CUSTOM_CREDENTIALS", content=secret_content
                )
            }
        ),
        {},
    )
    sandbox = _Daytona().sandbox
    paths = mount_credential_files(sandbox, secret_values)
    assert (
        secret_values["CUSTOM_CREDENTIALS"]
        == "/run/futureagi/credential-CUSTOM_CREDENTIALS"
    )
    assert sandbox.fs.uploads[secret_values["CUSTOM_CREDENTIALS"]] == secret_content
    assert paths == [secret_values["CUSTOM_CREDENTIALS"]]
    assert any(
        "chmod 0600 " + paths[0] in command for command in sandbox.process.exec_calls
    )


from simulate.tests.test_hosted_harness_gateway import provided_bundle_launch  # noqa: E402,F401


def test_gateway_launch_mounts_generic_file_in_private_secret_map(request, monkeypatch):
    import json

    from simulate.services.harness_credentials import encode_credential_file

    secret_content = b"private mounted credential"
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda self, job: {
            "CUSTOM_CREDENTIALS": encode_credential_file(
                "CUSTOM_CREDENTIALS", secret_content
            )
        },
    )
    command, uploads = request.getfixturevalue("provided_bundle_launch")
    secret_values = json.loads(uploads["/run/futureagi/secrets.json"])
    assert (
        secret_values["CUSTOM_CREDENTIALS"]
        == "/run/futureagi/credential-CUSTOM_CREDENTIALS"
    )
    assert uploads[secret_values["CUSTOM_CREDENTIALS"]] == secret_content
    assert secret_content.decode() not in command.command
