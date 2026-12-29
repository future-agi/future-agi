"""LiveKit server URL address policy at save boundaries and resolver hooks."""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rest_framework import status

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.serializers.agent_definition import (
    AgentDefinitionSerializer,
    AgentDefinitionUpdateSerializer,
)
from simulate.serializers.requests.agent_definition import (
    AgentDefinitionCreateRequestSerializer,
    AgentDefinitionEditRequestSerializer,
)
from simulate.services import livekit_url_policy as policy

CREATE_URL = "/simulate/agent-definitions/create/"


def _addrinfo(*ips: str) -> list[tuple]:
    entries = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
        entries.append((family, socket.SOCK_STREAM, 0, "", sockaddr))
    return entries


def _voice_payload(livekit_url: str, **overrides) -> dict:
    payload = {
        "agent_type": "voice",
        "agent_name": "LiveKit URL Guard Agent",
        "provider": "livekit_bridge",
        "languages": ["en"],
        "commit_message": "Initial connect",
        "inbound": True,
        "target_speaks_first": True,
        "description": "Greet callers.",
        "livekit_agent_name": "front-desk",
        "livekit_url": livekit_url,
        "livekit_api_key": "lk-key-123456",
        "livekit_api_secret": "lk-secret-123456",
        "livekit_config_json": {},
        "livekit_max_concurrency": 5,
    }
    payload.update(overrides)
    return payload


ALWAYS_DISALLOWED_URLS = [
    "wss://127.0.0.1:7880",
    "wss://[::1]:7880",
    "wss://[::ffff:127.0.0.1]:7880",
    "wss://127.1:7880",
    "wss://2130706433",
    "wss://0x7f000001",
    "wss://127.0.0.1.",
    "wss://127\u30020\u30020\u30021",
    "wss://0.0.0.0:7880",
    "wss://169.254.169.254",
    "wss://[::ffff:a9fe:a9fe]",
    "wss://[64:ff9b::169.254.169.254]",
    "wss://[fd00:ec2::254]",
    "wss://100.100.100.200",
    "wss://168.63.129.16",
    "wss://metadata.google.internal",
    "wss://metadata.goog",
    "wss://instance-data.ec2.internal",
    "wss://localhost:7880",
    "wss://sub.localhost:7880",
    "wss://lk.example.com:6379",
    "wss://lk.example.com:5432",
    "wss://lk.example.com:3306",
    "wss://lk.example.com:27017",
    "wss://lk.example.com:9200",
    "wss://lk.example.com:11211",
    "wss://lk.example.com:2379",
    "wss://lk.example.com:0",
    "wss://user:pass@lk.example.com",
    "wss://@lk.example.com",
    "wss://lk.example.com\\@other.example",
    "wss://lk.example.com\r\nX-Test: 1",
    "ws://127.0.0.1:7880",
    "http://169.254.169.254",
]

PRIVATE_URLS = [
    "wss://10.0.0.5:7880",
    "wss://172.16.0.5:7880",
    "wss://192.168.1.5:7880",
    "wss://100.64.0.5:7880",
    "wss://[fc00::1]:7880",
    "ws://10.0.0.5:7880",
    "http://10.0.0.5:7880",
]


@pytest.mark.parametrize("bad_url", ALWAYS_DISALLOWED_URLS)
def test_serializers_reject_disallowed_livekit_urls(monkeypatch, bad_url):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)

    create_s = AgentDefinitionCreateRequestSerializer(data=_voice_payload(bad_url))
    assert not create_s.is_valid(), bad_url
    assert "livekit_url" in create_s.errors, bad_url

    edit_s = AgentDefinitionEditRequestSerializer(data={"livekit_url": bad_url})
    assert not edit_s.is_valid(), bad_url
    assert "livekit_url" in edit_s.errors, bad_url

    model_payload = _voice_payload(bad_url)
    model_payload.pop("commit_message", None)
    model_s = AgentDefinitionSerializer(data=model_payload)
    assert not model_s.is_valid(), bad_url
    assert "livekit_url" in model_s.errors, bad_url

    update_s = AgentDefinitionUpdateSerializer(data={"livekit_url": bad_url})
    assert not update_s.is_valid(), bad_url
    assert "livekit_url" in update_s.errors, bad_url


@pytest.mark.parametrize("private_url", PRIVATE_URLS)
def test_private_urls_refused_by_default_and_allowed_with_opt_in(
    monkeypatch,
    private_url,
):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    refused = AgentDefinitionCreateRequestSerializer(data=_voice_payload(private_url))
    assert not refused.is_valid(), private_url
    assert "livekit_url" in refused.errors

    monkeypatch.setenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", "true")
    allowed = AgentDefinitionCreateRequestSerializer(data=_voice_payload(private_url))
    assert allowed.is_valid(), allowed.errors


@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://127.0.0.1:7880",
        "wss://169.254.169.254",
        "wss://metadata.google.internal",
        "wss://localhost:7880",
        "wss://lk.example.com:6379",
        "ws://93.184.216.34:7880",
        "http://93.184.216.34:7880",
    ],
)
def test_never_allowed_and_public_plaintext_stay_refused_with_private_opt_in(
    monkeypatch,
    bad_url,
):
    monkeypatch.setenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", "true")
    serializer = AgentDefinitionCreateRequestSerializer(data=_voice_payload(bad_url))
    assert not serializer.is_valid(), bad_url
    assert "livekit_url" in serializer.errors


@pytest.mark.parametrize(
    "resolved_ips",
    [
        ("127.0.0.1",),
        ("169.254.169.254",),
        ("10.0.0.5",),
        ("93.184.216.34", "169.254.169.254"),
        ("93.184.216.34", "10.0.0.5"),
    ],
)
def test_save_rejects_hostname_resolving_to_disallowed_ip(monkeypatch, resolved_ips):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    with patch.object(
        policy.socket,
        "getaddrinfo",
        return_value=_addrinfo(*resolved_ips),
    ):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload("wss://sneaky.livekit.example"),
        )
        assert not serializer.is_valid()
        assert "livekit_url" in serializer.errors


def test_save_accepts_public_or_unresolvable_wss_and_https_hosts(monkeypatch):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    with patch.object(
        policy.socket,
        "getaddrinfo",
        return_value=_addrinfo("93.184.216.34"),
    ):
        public_s = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload("wss://public.livekit.example"),
        )
        assert public_s.is_valid(), public_s.errors

    with patch.object(
        policy.socket,
        "getaddrinfo",
        side_effect=socket.gaierror("name not known"),
    ):
        offline_s = AgentDefinitionCreateRequestSerializer(
            data=_voice_payload("https://offline.livekit.example"),
        )
        assert offline_s.is_valid(), offline_s.errors


@pytest.mark.django_db
def test_api_create_edit_and_version_create_reject_disallowed_livekit_urls(
    auth_client,
    organization,
    workspace,
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    before_agents = AgentDefinition.objects.count()

    # 1. Create endpoint refuses disallowed URL without writing any row.
    bad_create = auth_client.post(
        CREATE_URL,
        _voice_payload("wss://169.254.169.254"),
        format="json",
    )
    assert bad_create.status_code == status.HTTP_400_BAD_REQUEST
    assert "livekit_url" in str(bad_create.json())
    assert AgentDefinition.objects.count() == before_agents

    # Create a valid agent first so we can verify the edit endpoint.
    with patch.object(
        policy.socket,
        "getaddrinfo",
        return_value=_addrinfo("93.184.216.34"),
    ):
        good_create = auth_client.post(
            CREATE_URL,
            _voice_payload("wss://valid.livekit.example"),
            format="json",
        )
    assert good_create.status_code == status.HTTP_201_CREATED, good_create.content
    agent_id = good_create.json()["agent"]["id"]

    # 2. Edit endpoint refuses disallowed URL and leaves stored URL untouched.
    bad_edit = auth_client.put(
        f"/simulate/agent-definitions/{agent_id}/edit/",
        {"livekit_url": "wss://127.0.0.1:7880"},
        format="json",
    )
    assert bad_edit.status_code == status.HTTP_400_BAD_REQUEST
    assert "livekit_url" in str(bad_edit.json())

    # 3. Version-create endpoint on a non-connected agent refuses disallowed
    # URLs with 400 and writes no new version.
    legacy_agent = AgentDefinition.objects.create(
        agent_name="Legacy LiveKit Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        inbound=True,
        description="Greet callers.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    initial_version = legacy_agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
        organization_id=organization.id,
        workspace=workspace,
    )
    ProviderCredentials.objects.create(
        agent_version=initial_version,
        provider_type=ProviderCredentials.ProviderType.LIVEKIT,
        api_key="lk-key-123456",
        api_secret="lk-secret-123456",
        server_url="wss://valid.livekit.example",
        agent_name="front-desk",
    )
    versions_before = AgentVersion.objects.filter(
        agent_definition_id=legacy_agent.id,
    ).count()
    for bad_url in (
        "wss://169.254.169.254",
        "wss://10.0.0.5:7880",
        "ws://new-plain.livekit.example:7880",
        "wss://metadata.google.internal",
        "wss://valid.livekit.example:6379",
    ):
        bad_ver = auth_client.post(
            f"/simulate/agent-definitions/{legacy_agent.id}/versions/create/",
            {
                "commit_message": "Attempt disallowed LiveKit URL",
                "provider": "livekit_bridge",
                "livekit_url": bad_url,
                "livekit_agent_name": "front-desk",
                "livekit_api_key": "lk-key-123456",
                "livekit_api_secret": "lk-secret-123456",
            },
            format="json",
        )
        assert bad_ver.status_code == status.HTTP_400_BAD_REQUEST, bad_url
        assert "livekit_url" in str(bad_ver.json()), bad_url

    versions_after = AgentVersion.objects.filter(
        agent_definition_id=legacy_agent.id,
    ).count()
    assert versions_after == versions_before
    stored = ProviderCredentials.objects.get(
        agent_version__agent_definition_id=legacy_agent.id,
    )
    assert stored.server_url == "wss://valid.livekit.example"


def test_call_time_policy_requires_resolution_and_pins_plaintext_private_ip(
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)

    # Unresolvable hostname is allowed on save, but refused at call time.
    with patch.object(
        policy.socket,
        "getaddrinfo",
        side_effect=socket.gaierror("NXDOMAIN"),
    ):
        with pytest.raises(policy.LiveKitUrlRefused) as exc_info:
            policy.validate_livekit_call_url("wss://missing.livekit.example")
        assert exc_info.value.message == policy.LIVEKIT_URL_NOT_FOUND_ERROR

    # Lookup timeout is refused at call time.
    with patch.object(policy, "run_before_deadline", side_effect=TimeoutError):
        with pytest.raises(policy.LiveKitUrlRefused) as exc_info:
            policy.validate_livekit_call_url("wss://slow.livekit.example")
        assert exc_info.value.message == policy.LIVEKIT_LOOKUP_TIMEOUT_ERROR

    # Public wss:// resolves cleanly and preserves hostname for TLS SNI.
    with patch.object(
        policy.socket,
        "getaddrinfo",
        return_value=_addrinfo("93.184.216.34"),
    ):
        target = policy.validate_livekit_call_url(
            "wss://public.livekit.example:8443/custom/path?foo=1",
        )
    assert target.http_base == "https://public.livekit.example:8443"
    assert target.ws_url == "wss://public.livekit.example:8443"
    assert target.addresses == ("93.184.216.34",)

    # Plaintext ws:// on private host pins ws_url to resolved IP when opt-in on.
    monkeypatch.setenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", "true")
    with patch.object(
        policy.socket,
        "getaddrinfo",
        return_value=_addrinfo("10.20.30.40"),
    ):
        private_target = policy.validate_livekit_call_url(
            "ws://lk-internal.corp:7880",
        )
    assert private_target.http_base == "http://lk-internal.corp:7880"
    assert private_target.ws_url == "ws://10.20.30.40:7880"
    assert private_target.plain is True


def test_livekit_address_resolver_checks_addresses_and_redirects():
    async def _run():
        resolver = policy.LiveKitAddressResolver(allow_private=False, plain=False)
        inner = MagicMock()
        inner.close = AsyncMock()
        resolver._resolver = inner

        inner.resolve = AsyncMock(
            return_value=[{"host": "169.254.169.254", "port": 443}],
        )
        with pytest.raises(policy.LiveKitUrlRefused):
            await resolver.resolve("rebind.example", 443)

        inner.resolve = AsyncMock(
            return_value=[{"host": "10.0.0.5", "port": 443}],
        )
        with pytest.raises(policy.LiveKitUrlRefused):
            await resolver.resolve("private.example", 443)

        with pytest.raises(policy.LiveKitUrlRefused):
            await resolver.resolve("public.example", 6379)

        with pytest.raises(policy.LiveKitUrlRefused):
            await resolver.resolve("metadata.google.internal", 443)

        inner.resolve = AsyncMock(
            return_value=[{"host": "93.184.216.34", "port": 443}],
        )
        ok = await resolver.resolve("public.example", 443)
        assert ok == [{"host": "93.184.216.34", "port": 443}]

        # Redirect hook closes the upstream response and raises LiveKitUrlRefused.
        trace = policy.refuse_livekit_redirects()
        fake_response = MagicMock()
        params = SimpleNamespace(response=fake_response)
        with pytest.raises(policy.LiveKitUrlRefused) as redir_exc:
            await trace.on_request_redirect[0](None, None, params)
        assert redir_exc.value.message == policy.LIVEKIT_REDIRECT_REFUSED_ERROR
        fake_response.close.assert_called_once()
        await resolver.close()

    asyncio.run(_run())
