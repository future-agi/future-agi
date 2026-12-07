import json
import socket
from unittest.mock import patch

import jwt
import pytest

from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from simulate.models import AgentDefinition, AgentVersion
from simulate.services.agent_definition import (
    MASKED_VALUE,
    mask_websocket_url,
    merge_websocket_secrets,
    sync_provider_credentials,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.views.livekit_api import (
    LIVEKIT_URL_ADDRESS_ERROR,
    LIVEKIT_URL_SECURE_ERROR,
)
from tfc.utils.ssrf_guard import SsrfResponse

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
VALIDATE = "/simulate/api/livekit/validate-credentials/"
HEADERS = {"Authorization": "Bearer ws-secret-token", "X-Team": "support"}
SOCKET_URL = "https://agent.example.com/socket?token=url-secret&region=us"
STORED_LIVEKIT_URL = "wss://stored.livekit.example"
LIVEKIT_VIEW = "simulate.views.livekit_api"
PUBLIC_ADDRESS = "93.184.216.34"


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


def _livekit_answer(url, **kwargs):
    """A LiveKit server's 200 answer; CreateRoom answers with the room asked for."""
    content = b"{}"
    if url.endswith("/CreateRoom"):
        content = json.dumps({"name": json.loads(kwargs["body"])["name"]}).encode()
    return SsrfResponse(200, {}, content, url)


def _check_masked_credentials(organization, workspace, livekit_agent, url):
    """Check the agent's masked LiveKit credentials against ``url``. Every host
    resolves to one public address and every LiveKit call answers 200."""
    resolved = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_ADDRESS, 0))]
    with (
        patch(f"{LIVEKIT_VIEW}.private_provider_urls_allowed", return_value=False),
        patch(f"{LIVEKIT_VIEW}._lookup", return_value=resolved),
        patch(f"{LIVEKIT_VIEW}.safe_fetch", side_effect=_livekit_answer) as fetch,
    ):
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


def _sent_claims(fetch, secret):
    """The JWT claims every LiveKit call carried, verified with ``secret``."""
    return [
        jwt.decode(
            call.kwargs["headers"]["Authorization"].removeprefix("Bearer "),
            secret,
            algorithms=["HS256"],
        )
        for call in fetch.call_args_list
    ]


def _store_livekit_url(livekit_agent, url):
    creds = livekit_agent.active_version.credentials
    type(creds).objects.filter(pk=creds.pk).update(server_url=url)
    return creds


def test_stored_livekit_credentials_go_only_to_the_stored_server(
    organization, workspace, livekit_agent
):
    response, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, STORED_LIVEKIT_URL
    )

    assert response.status_code == 200, response.content
    assert response.json()["result"] == {"valid": True}
    assert [call.args[0] for call in fetch.call_args_list] == [
        "https://stored.livekit.example/twirp/livekit.RoomService/CreateRoom",
        "https://stored.livekit.example/twirp/livekit.RoomService/DeleteRoom",
    ]
    claims = _sent_claims(fetch, "stored-secret-value-32-characters")
    assert [claim["iss"] for claim in claims] == ["APIstoredkey123"] * 2


def test_a_check_against_a_new_server_needs_the_key_and_secret_again(
    organization, workspace, livekit_agent
):
    response, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, "wss://someone-else.example"
    )

    assert response.status_code == 400, response.content
    assert "API key and secret again" in str(response.data)
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "stored_url",
    [
        "wss://127.0.0.1:7880",
        "wss://169.254.169.254",
        "wss://[::1]:7880",
    ],
)
def test_a_stored_loopback_or_metadata_url_is_refused(
    organization, workspace, livekit_agent, stored_url
):
    _store_livekit_url(livekit_agent, stored_url)

    response, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, stored_url
    )

    assert response.status_code == 400, response.content
    assert LIVEKIT_URL_ADDRESS_ERROR in str(response.data)
    fetch.assert_not_called()


def test_a_stored_plain_ws_url_is_refused_with_the_re_save_message_and_kept(
    organization, workspace, livekit_agent
):
    stored_url = "ws://stored.livekit.example"
    creds = _store_livekit_url(livekit_agent, stored_url)

    response, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, stored_url
    )

    assert response.status_code == 400, response.content
    assert LIVEKIT_URL_SECURE_ERROR in str(response.data)
    fetch.assert_not_called()
    creds.refresh_from_db()
    assert creds.server_url == stored_url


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

    response, fetch = _check_masked_credentials(
        organization, workspace, livekit_agent, "wss://someone-else.example"
    )

    # The masked values are sent as they are, to the server the request names.
    assert response.status_code == 200, response.content
    assert all(
        call.args[0].startswith("https://someone-else.example/twirp/")
        for call in fetch.call_args_list
    )
    claims = _sent_claims(fetch, MASKED_VALUE)
    assert claims
    assert all(claim["iss"] == MASKED_VALUE for claim in claims)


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
