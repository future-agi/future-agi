from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion, RunTest
from simulate.models.agent_definition import ProviderCredentials
from simulate.serializers.agent_definition import AgentDefinitionSerializer
from simulate.serializers.response.agent_definition import (
    AgentDefinitionResponseSerializer,
)
from simulate.serializers.response.agent_version import AgentVersionResponseSerializer
from simulate.serializers.run_test import RunTestSerializer
from simulate.services.agent_definition import (
    MASKED_VALUE,
    is_masked,
    mask_websocket_url,
    merge_websocket_secrets,
    sync_provider_credentials,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.views.run_test import _run_test_read_queryset

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
VALIDATE = "/simulate/api/livekit/validate-credentials/"
HEADERS = {"Authorization": "Bearer ws-secret-token", "X-Team": "support"}
SOCKET_URL = "https://agent.example.com/socket?token=url-secret&region=us"
STORED_LIVEKIT_URL = "wss://stored.livekit.example"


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
def vapi_versions(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Phone agent",
        agent_type="voice",
        provider="vapi",
        inbound=True,
        languages=["en"],
        workspace=workspace,
        organization=organization,
        assistant_id="snapshot-assistant",
        api_key="definition-example-key",
    )
    active = agent.create_version("Active", "Ready", status="active", version_number=2)
    latest = agent.create_version("Draft", "Second", status="draft")
    agent.assistant_id = "definition-assistant"
    agent.save(update_fields=["assistant_id"])
    return agent, active, latest


def _vapi_run(agent, pin):
    run = RunTest.objects.create(
        name="Phone run",
        organization=agent.organization,
        workspace=agent.workspace,
        agent_definition=agent,
        agent_version=pin,
    )
    return _run_test_read_queryset(RunTest.objects.all()).get(pk=run.pk)


@pytest.mark.parametrize("viewer", [False, True])
@pytest.mark.parametrize("pinned", [False, True])
def test_vapi_runs_show_the_pinned_or_latest_pair(
    vapi_versions, viewer, pinned, django_assert_num_queries
):
    agent, active, latest = vapi_versions
    # The active version has its own credentials. The newer draft has none,
    # so its legacy row uses its own owning version's snapshot assistant.
    ProviderCredentials.objects.create(
        agent_version=active,
        provider_type="vapi",
        api_key="active-example-key",
        assistant_id="active-assistant",
    )
    owner = agent.create_version("Old", "Import", status="archived", version_number=1)
    owner.configuration_snapshot["assistant_id"] = "legacy-assistant"
    owner.save(update_fields=["configuration_snapshot"])
    ProviderCredentials.objects.create(
        agent_version=owner,
        agent_definition=agent,
        provider_type="vapi",
        api_key="legacy-example-key",
    )
    run = _vapi_run(agent, active if pinned else None)
    with django_assert_num_queries(0):
        data = RunTestSerializer(run, context={"read_only_user": viewer}).data

    definition = data["agent_definition_detail"]
    assert definition["assistant_id"] == "active-assistant"
    assert definition["api_key"] == ("" if viewer else mask_key("active-example-key"))
    detail = data["agent_version"]
    assert detail["id"] == (active.pk if pinned else latest.pk)
    assert detail["configuration_snapshot"]["assistant_id"] == (
        "active-assistant" if pinned else "legacy-assistant"
    )
    if viewer:
        assert "api_key" not in detail
    else:
        assert detail["api_key"] == mask_key(
            "active-example-key" if pinned else "legacy-example-key"
        )


@pytest.mark.parametrize("viewer", [False, True])
@pytest.mark.parametrize(
    ("provider", "row_key", "assistant", "key"),
    [
        (None, None, "definition-assistant", "defi...-key"),
        ("vapi", "", "definition-assistant", "defi...-key"),
        ("vapi", "active-example-key", "row-assistant", "acti...-key"),
        ("vapi", "enc::unreadable", "", MASKED_VALUE),
        ("retell", "retell-key", "", ""),
    ],
    ids=["missing", "empty", "version", "unreadable", "other-provider"],
)
def test_vapi_reads_do_not_mix_the_snapshot_with_another_key(
    vapi_versions, viewer, provider, row_key, assistant, key
):
    agent, active, _ = vapi_versions
    if provider:
        ProviderCredentials.objects.create(
            agent_version=active,
            provider_type=provider,
            api_key=row_key,
            assistant_id="row-assistant",
        )
    context = {"read_only_user": viewer}
    for serializer in (AgentDefinitionSerializer, AgentDefinitionResponseSerializer):
        data = serializer(agent, context=context).data
        assert data["api_key"] == ("" if viewer else key)
        assert data["assistant_id"] == assistant

    version = AgentVersionResponseSerializer(active, context=context).data
    assert version["api_key"] == (None if viewer else key or None)
    assert version["configuration_snapshot"]["assistant_id"] == assistant
    assert active.configuration_snapshot["assistant_id"] == "snapshot-assistant"

    run = RunTestSerializer(_vapi_run(agent, active), context=context).data
    detail = run["agent_version"]
    assert detail["configuration_snapshot"]["assistant_id"] == assistant
    if viewer or not assistant:
        assert "api_key" not in detail
    else:
        assert detail["api_key"] == key


def test_vapi_saved_version_shows_the_same_pair_as_its_detail(vapi_versions):
    agent, active, _ = vapi_versions
    key = "selected-example-key"
    ProviderCredentials.objects.create(
        agent_version=active, provider_type="vapi", api_key=key, assistant_id="selected"
    )
    client = _member_client(agent.organization, agent.workspace)
    versions = f"{AGENTS}{agent.pk}/versions/"
    saved = client.post(
        f"{versions}create/",
        {"commit_message": "Keep the selected assistant", "api_key": mask_key(key)},
        format="json",
    )
    assert saved.status_code == 201, saved.content
    created = saved.json()["version"]
    detail = client.get(f"{versions}{created['id']}/")
    assert detail.status_code == 200, detail.content
    for data in (created, detail.json()):
        assert data["api_key"] == mask_key(key)
        assert data["configuration_snapshot"]["assistant_id"] == "selected"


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


def _fake_livekit_api():
    fake_api = MagicMock()
    fake_api.room.create_room = AsyncMock()
    fake_api.room.delete_room = AsyncMock()
    fake_api.aclose = AsyncMock()
    return MagicMock(return_value=fake_api)


def _check_masked_credentials(organization, workspace, livekit_agent, url):
    livekit_api = _fake_livekit_api()
    with patch("livekit.api.LiveKitAPI", livekit_api):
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
    return response, livekit_api


def test_stored_livekit_credentials_go_only_to_the_stored_server(
    organization, workspace, livekit_agent
):
    response, livekit_api = _check_masked_credentials(
        organization, workspace, livekit_agent, STORED_LIVEKIT_URL
    )

    assert response.status_code == 200, response.content
    sent = livekit_api.call_args.kwargs
    assert sent["url"] == STORED_LIVEKIT_URL.replace("wss://", "https://")
    assert sent["api_key"] == "APIstoredkey123"


def test_a_check_against_a_new_server_needs_the_key_and_secret_again(
    organization, workspace, livekit_agent
):
    response, livekit_api = _check_masked_credentials(
        organization, workspace, livekit_agent, "wss://someone-else.example"
    )

    assert response.status_code == 400, response.content
    assert "API key and secret again" in str(response.data)
    livekit_api.assert_not_called()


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
    fresher = "https://agent.example.com/socket?token=rotated-secret&region=us"
    written = []

    def a_save_lands_meanwhile(value):
        if not written:
            written.append(fresher)
            AgentDefinition.objects.filter(id=socket_agent.id).update(
                websocket_url=fresher
            )
        return is_masked(value)

    with patch(
        "simulate.views.agent_definition.is_masked", side_effect=a_save_lands_meanwhile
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

    _, livekit_api = _check_masked_credentials(
        organization, workspace, livekit_agent, "wss://someone-else.example"
    )

    sent = livekit_api.call_args.kwargs
    assert sent["api_key"] == MASKED_VALUE
    assert sent["api_secret"] == MASKED_VALUE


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
