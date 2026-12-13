"""A customer LiveKit URL must not point at an internal address.

Covers the save-time check (agent create/edit validator and the
POST .../versions/create/ route) and the hosted-harness cancel cleanup request
in phone_telephony. The voice bridge is covered in
ee/voice/tests/test_livekit_connector_security.py.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import serializers, status

from simulate.models import AgentDefinition, AgentVersion
from simulate.serializers.requests.agent_definition import (
    validate_agent_edit_changes,
    validate_livekit_url_value,
)
from simulate.services.phone_telephony import _livekit_room_request
from tfc.utils.ssrf_guard import SsrfBlocked

PUBLIC_IP = "93.184.216.34"

INTERNAL_URLS = [
    "wss://169.254.169.254/livekit",  # cloud metadata
    "https://169.254.169.254",
    "wss://metadata.google.internal",
    "https://10.0.0.5:7880",  # private
    "wss://192.168.1.10",
    "wss://172.16.0.1",
    "https://127.0.0.1:7880",  # loopback
    "wss://localhost:7880",
    "wss://lk.localhost",
    "https://[::1]:7880",
    "wss://[::ffff:127.0.0.1]:7880",  # IPv6-mapped IPv4
    "wss://[::ffff:169.254.169.254]",
    "wss://[::ffff:10.0.0.5]",
    "https://2130706433:7880",  # integer form of 127.0.0.1
    "https://0x7f000001",  # hex form of 127.0.0.1
    "https://0177.0.0.1",  # octal form of 127.0.0.1
    "wss://0.0.0.0",
]


def _resolves_to(ip):
    return lambda host, port, *a, **kw: [(2, 1, 6, "", (ip, 443))]


@pytest.mark.parametrize("url", INTERNAL_URLS)
def test_validator_refuses_internal_livekit_urls(url):
    with pytest.raises(serializers.ValidationError):
        validate_livekit_url_value(url)


@pytest.mark.parametrize("url", INTERNAL_URLS)
def test_validator_refuses_internal_hosts_even_with_legacy_schemes(url):
    legacy = url.replace("wss://", "ws://").replace("https://", "http://")
    with pytest.raises(serializers.ValidationError):
        validate_livekit_url_value(legacy, allow_legacy_schemes=True)


@pytest.mark.parametrize("ip", ["10.1.2.3", "127.0.0.1", "169.254.169.254", "::1"])
def test_validator_refuses_a_name_that_resolves_to_an_internal_address(monkeypatch, ip):
    monkeypatch.setattr("socket.getaddrinfo", _resolves_to(ip))
    with pytest.raises(serializers.ValidationError):
        validate_livekit_url_value("wss://rebind.example.com")


def test_validator_accepts_a_public_livekit_url(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolves_to(PUBLIC_IP))
    assert (
        validate_livekit_url_value("wss://project.livekit.example")
        == "wss://project.livekit.example"
    )
    assert validate_livekit_url_value(f"https://{PUBLIC_IP}:7880") == (
        f"https://{PUBLIC_IP}:7880"
    )


@pytest.mark.parametrize("url", ["wss://169.254.169.254", "https://10.0.0.5"])
def test_agent_edit_refuses_internal_livekit_url(url):
    with pytest.raises(serializers.ValidationError) as exc_info:
        validate_agent_edit_changes(None, {"livekit_url": url})
    assert "livekit_url" in exc_info.value.detail


# ---------------------------------------------------------------------------
# POST /simulate/agent-definitions/{id}/versions/create/
# ---------------------------------------------------------------------------


@pytest.fixture
def livekit_agent(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="LiveKit Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=False,
        description="LiveKit agent",
        provider="livekit",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    agent.create_version(
        description="Initial version",
        commit_message="First version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    return agent


def _create_version(auth_client, agent, livekit_url):
    return auth_client.post(
        f"/simulate/agent-definitions/{agent.id}/versions/create/",
        {
            "commit_message": "point LiveKit somewhere",
            "provider": "livekit",
            "livekit_url": livekit_url,
            "livekit_agent_name": "receptionist-1",
            "livekit_api_key": "APIlivekit-key-abc123",
            "livekit_api_secret": "livekit-secret-def456ghi",
        },
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://169.254.169.254/livekit",
        "https://10.0.0.5",
        "https://127.0.0.1:7880",
        "wss://[::ffff:127.0.0.1]:7880",
    ],
)
def test_create_version_refuses_internal_livekit_url(
    auth_client, livekit_agent, bad_url
):
    versions_before = livekit_agent.versions.count()

    response = _create_version(auth_client, livekit_agent, bad_url)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "livekit_url" in response.content.decode()
    assert livekit_agent.versions.count() == versions_before


@pytest.mark.integration
@pytest.mark.api
def test_create_version_accepts_public_livekit_url(auth_client, livekit_agent):
    url = f"wss://{PUBLIC_IP}:7880"

    response = _create_version(auth_client, livekit_agent, url)

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert livekit_agent.latest_version.credentials.server_url == url


# ---------------------------------------------------------------------------
# POST /simulate/agent-definitions/create/ and PUT .../edit/
# ---------------------------------------------------------------------------


def _create_livekit_agent(auth_client, name, livekit_url):
    return auth_client.post(
        "/simulate/agent-definitions/create/",
        {
            "agent_type": "voice",
            "agent_name": name,
            "provider": "livekit_bridge",
            "languages": ["en"],
            "commit_message": "Connected from Agents",
            "inbound": True,
            "target_speaks_first": True,
            "description": "Greet callers.",
            "livekit_agent_name": "front-desk",
            "livekit_url": livekit_url,
            "livekit_api_key": "lk-key-123456",
            "livekit_api_secret": "lk-secret-123456",
            "livekit_config_json": {},
            "livekit_max_concurrency": 5,
        },
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://169.254.169.254",
        "https://10.0.0.5",
        "https://127.0.0.1",
        "wss://[::ffff:127.0.0.1]",
    ],
)
def test_create_agent_refuses_internal_livekit_url(auth_client, bad_url):
    name = "Internal LiveKit"

    response = _create_livekit_agent(auth_client, name, bad_url)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "livekit_url" in response.content.decode()
    assert not AgentDefinition.objects.filter(agent_name=name).exists()


@pytest.mark.integration
@pytest.mark.api
def test_create_agent_accepts_public_livekit_url(auth_client):
    response = _create_livekit_agent(
        auth_client, "Public LiveKit", f"wss://{PUBLIC_IP}"
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://169.254.169.254",
        "https://10.0.0.5",
        "https://127.0.0.1",
        "wss://[::ffff:127.0.0.1]",
    ],
)
def test_edit_agent_refuses_internal_livekit_url(auth_client, livekit_agent, bad_url):
    response = auth_client.put(
        f"/simulate/agent-definitions/{livekit_agent.id}/edit/",
        {"livekit_url": bad_url},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "livekit_url" in response.content.decode()


# ---------------------------------------------------------------------------
# Hosted-harness cancel cleanup request (phone_telephony)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "wss://169.254.169.254",
        "https://10.0.0.5:7880",
        "https://127.0.0.1:7880",
        "wss://[::ffff:127.0.0.1]",
    ],
)
def test_room_request_refuses_internal_url_before_any_request(url):
    with (
        patch("simulate.services.phone_telephony.requests.post") as post,
        pytest.raises(SsrfBlocked),
    ):
        _livekit_room_request(
            url=url, api_key="k", api_secret="s", method="ListRooms", body={}
        )
    post.assert_not_called()


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_room_request_does_not_follow_redirects(monkeypatch, code):
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", _resolves_to(PUBLIC_IP)
    )
    redirect = SimpleNamespace(
        status_code=code,
        headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        content=b"",
        raise_for_status=lambda: None,
    )
    with (
        patch(
            "simulate.services.phone_telephony.requests.post", return_value=redirect
        ) as post,
        pytest.raises(ValueError, match="Refused redirect"),
    ):
        _livekit_room_request(
            url="wss://project.livekit.example",
            api_key="k",
            api_secret="s",
            method="ListRooms",
            body={},
        )
    assert post.call_count == 1
    assert post.call_args.kwargs["allow_redirects"] is False
