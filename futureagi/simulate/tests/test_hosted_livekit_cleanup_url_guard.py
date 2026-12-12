"""Outbound destination checks for hosted-harness LiveKit room cleanup.

Hosted-harness cleanup calls ``LIVEKIT_URL`` through ``livekit_https_origin``
and ``tfc.utils.ssrf_guard.safe_fetch``: private, loopback, link-local,
metadata, and non-HTTPS/WSS targets are rejected before any outbound connection
is opened, redirects are not followed, DNS rebinding during deletion aborts
cleanup, and valid public LiveKit URLs still delete and verify rooms through
the pinned public IP without environment proxies.
"""

from __future__ import annotations

import io
import ipaddress
import json
import socket
from unittest.mock import patch

import pytest
import requests
import urllib3

from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV
from simulate.services import harness_cancel
from simulate.services.harness_cancel import (
    Confirmation,
    ProviderCalls,
    provider_calls,
)
from simulate.services.phone_telephony import cleanup_livekit_rooms
from simulate.tasks.hosted_harness_cancel import confirm_hosted_harness_provider_cancel
from simulate.tests.test_harness_cancel import _LIVEKIT, _canceled, _job
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from tfc.utils.ssrf_guard import SsrfBlocked

_PUBLIC_IP = "93.184.215.14"


def _answers(*addresses: str):
    remaining = iter(addresses)
    last = addresses[-1]

    def resolve(_host, _port, *_args, **_kwargs):
        address = next(remaining, last)
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sockaddr = (address, 0, 0, 0) if family is socket.AF_INET6 else (address, 0)
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    return resolve


def _http_response(payload: object, *, status: int = 200, headers: dict | None = None):
    raw = b"" if payload is None else json.dumps(payload).encode()
    return urllib3.HTTPResponse(
        body=io.BytesIO(raw),
        headers=headers or {},
        status=status,
        preload_content=False,
    )


@pytest.mark.parametrize(
    "blocked_url",
    [
        "wss://metadata.google.internal",
        "wss://metadata.google.internal.",
        "https://instance-data.ec2.internal",
        "http://public.livekit.example",
        "ws://public.livekit.example",
        "https://user:pass@public.livekit.example",
        "wss://public.livekit.example/path\\segment",
        "wss://public.livekit.example/path\tsegment",
        "public.livekit.example",
    ],
)
def test_cleanup_livekit_rooms_refuses_disallowed_origins_before_dns(
    monkeypatch, blocked_url
):
    def fail_dns(*_args, **_kwargs):
        raise AssertionError("disallowed origin must be rejected before DNS")

    def fail_connect(address, *_args, **_kwargs):
        raise AssertionError(f"unexpected outbound connection to {address}")

    def fail_requests_post(*_args, **_kwargs):
        raise AssertionError("plain requests.post must not be used")

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fail_dns)
    monkeypatch.setattr("urllib3.util.connection.create_connection", fail_connect)
    monkeypatch.setattr("requests.post", fail_requests_post)

    with pytest.raises(SsrfBlocked):
        cleanup_livekit_rooms(
            room_prefixes=("harness-12345678-",),
            url=blocked_url,
            api_key="lk-key",
            api_secret="lk-secret",
        )


@pytest.mark.parametrize(
    "blocked_url",
    [
        "https://10.0.0.5",
        "wss://192.168.1.10",
        "wss://172.16.0.8",
        "wss://127.0.0.1:7880",
        "wss://[::1]",
        "https://169.254.169.254",
        "wss://[fd00:ec2::254]",
        "wss://100.100.100.200",
        "wss://168.63.129.16",
    ],
)
def test_cleanup_livekit_rooms_refuses_private_and_metadata_ip_literals(
    monkeypatch, blocked_url
):
    connected: list = []

    def resolve_ip_literal(host, _port, *_args, **_kwargs):
        parsed = ipaddress.ip_address(host)
        family = socket.AF_INET6 if parsed.version == 6 else socket.AF_INET
        sockaddr = (host, 0, 0, 0) if family is socket.AF_INET6 else (host, 0)
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    def fail_connect(address, *_args, **_kwargs):
        connected.append(address)
        raise AssertionError(f"unexpected outbound connection to {address}")

    def fail_requests_post(*_args, **_kwargs):
        raise AssertionError("plain requests.post must not be used")

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", resolve_ip_literal)
    monkeypatch.setattr("urllib3.util.connection.create_connection", fail_connect)
    monkeypatch.setattr("requests.post", fail_requests_post)

    with pytest.raises(SsrfBlocked):
        cleanup_livekit_rooms(
            room_prefixes=("harness-12345678-",),
            url=blocked_url,
            api_key="lk-key",
            api_secret="lk-secret",
        )

    assert connected == []


@pytest.mark.parametrize(
    ("address", "private_opt_in"),
    [
        ("10.0.0.5", "false"),
        ("10.0.0.5", "true"),
        ("127.0.0.1", "true"),
        ("169.254.169.254", "false"),
        ("169.254.169.254", "true"),
        ("fd00:ec2::254", "true"),
        ("100.64.0.1", "true"),
        ("168.63.129.16", "true"),
    ],
)
def test_cleanup_livekit_rooms_refuses_private_and_metadata_dns_answers(
    monkeypatch, address, private_opt_in
):
    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, private_opt_in)
    connected: list = []

    def fail_connect(target, *_args, **_kwargs):
        connected.append(target)
        raise AssertionError(f"unexpected outbound connection to {target}")

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _answers(address))
    monkeypatch.setattr("urllib3.util.connection.create_connection", fail_connect)

    with pytest.raises(SsrfBlocked):
        cleanup_livekit_rooms(
            room_prefixes=("harness-12345678-",),
            url="wss://customer.livekit.example",
            api_key="lk-key",
            api_secret="lk-secret",
        )

    assert connected == []


@pytest.mark.django_db
@pytest.mark.usefixtures("readiness_on")
@pytest.mark.parametrize("source", ["secret", "config"])
@pytest.mark.parametrize(
    ("livekit_url", "resolved_ip"),
    [
        ("https://10.0.0.5", "10.0.0.5"),
        ("wss://169.254.169.254", "169.254.169.254"),
        ("wss://metadata.google.internal", _PUBLIC_IP),
        ("wss://rebind.livekit.example", "169.254.169.254"),
    ],
)
def test_provider_cancel_refuses_private_livekit_url_without_connecting_or_retrying(
    user, workspace, storage, monkeypatch, source, livekit_url, resolved_ip
):
    agent = (
        {**_LIVEKIT, "config": {"livekit_url": livekit_url}}
        if source == "config"
        else _LIVEKIT
    )
    secrets = (
        {"LIVEKIT_API_KEY": "lk-key", "LIVEKIT_API_SECRET": "lk-secret"}
        if source == "config"
        else {
            "LIVEKIT_URL": livekit_url,
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        }
    )
    job = _canceled(user, workspace, storage, f"lk-{source}", agent=agent)
    connected: list = []

    def fail_connect(target, *_args, **_kwargs):
        connected.append(target)
        raise AssertionError(f"unexpected outbound connection to {target}")

    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", _answers(resolved_ip)
    )
    monkeypatch.setattr("urllib3.util.connection.create_connection", fail_connect)

    with patch.object(harness_cancel, "_job_secrets", return_value=secrets):
        assert provider_calls(job) is ProviderCalls.UNKNOWN
        result = confirm_hosted_harness_provider_cancel._original_func(str(job.id))

    assert result == {"job_id": str(job.id), "confirmed": False}
    job.refresh_from_db()
    assert job.cancel_confirmed_by == Confirmation.PROVIDER_UNCHECKED
    assert connected == []


def test_cleanup_livekit_rooms_aborts_on_dns_rebinding_during_delete(monkeypatch):
    seen_hosts: list[str] = []

    def fake_request(pool, method, path, **_kwargs):
        seen_hosts.append(pool.host)
        assert method == "POST"
        assert path == "/twirp/livekit.RoomService/ListRooms"
        return _http_response({"rooms": [{"name": "harness-12345678-r1"}]})

    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        _answers(_PUBLIC_IP, "169.254.169.254"),
    )
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", fake_request)

    with pytest.raises(SsrfBlocked):
        cleanup_livekit_rooms(
            room_prefixes=("harness-12345678-",),
            url="wss://rebind.livekit.example",
            api_key="lk-key",
            api_secret="lk-secret",
        )

    assert seen_hosts == [_PUBLIC_IP]


@pytest.mark.parametrize("redirect_status", [301, 302, 307, 308])
def test_cleanup_livekit_rooms_does_not_follow_redirects(monkeypatch, redirect_status):
    calls: list[str] = []

    def fake_request(pool, method, path, **kwargs):
        assert pool.host == _PUBLIC_IP
        assert method == "POST"
        assert kwargs["redirect"] is False
        calls.append(path)
        return _http_response(
            None,
            status=redirect_status,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        )

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _answers(_PUBLIC_IP))
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", fake_request)
    secrets = {
        "LIVEKIT_URL": "wss://customer.livekit.example",
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
    }

    with patch.object(harness_cancel, "_job_secrets", return_value=secrets):
        assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.UNREACHABLE

    assert calls == ["/twirp/livekit.RoomService/ListRooms"]


def test_cleanup_livekit_rooms_handles_auth_rejection_and_non_object_json(monkeypatch):
    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _answers(_PUBLIC_IP))
    secrets = {
        "LIVEKIT_URL": "wss://customer.livekit.example",
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
    }

    monkeypatch.setattr(
        urllib3.HTTPConnectionPool,
        "request",
        lambda *_args, **_kwargs: _http_response(None, status=401),
    )
    with patch.object(harness_cancel, "_job_secrets", return_value=secrets):
        assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.KEY_REJECTED

    monkeypatch.setattr(
        urllib3.HTTPConnectionPool,
        "request",
        lambda *_args, **_kwargs: _http_response(["not-an-object"], status=200),
    )
    with patch.object(harness_cancel, "_job_secrets", return_value=secrets):
        assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.UNREACHABLE


def test_cleanup_livekit_rooms_succeeds_for_public_url_pinned_ip_ignoring_env_proxy(
    monkeypatch,
):
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("ALL_PROXY", "http://10.0.0.1:3128")
    active_rooms = {"harness-12345678-call-1", "other-room"}
    recorded: list[tuple[str, int, str, str]] = []

    def fake_request(pool, method, path, **kwargs):
        assert method == "POST"
        assert kwargs["redirect"] is False
        host_header = kwargs["headers"]["Host"]
        recorded.append((pool.host, pool.port, host_header, path))
        body = json.loads(kwargs["body"].decode())
        if path.endswith("/DeleteRoom"):
            active_rooms.discard(body["room"])
            return _http_response({})
        return _http_response(
            {"rooms": [{"name": name} for name in sorted(active_rooms)]}
        )

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _answers(_PUBLIC_IP))
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", fake_request)
    secrets = {
        "LIVEKIT_URL": "wss://customer.livekit.example/ignored?q=1",
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
    }

    with patch.object(harness_cancel, "_job_secrets", return_value=secrets):
        assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.ENDED

    assert active_rooms == {"other-room"}
    assert recorded == [
        (
            _PUBLIC_IP,
            443,
            "customer.livekit.example",
            "/twirp/livekit.RoomService/ListRooms",
        ),
        (
            _PUBLIC_IP,
            443,
            "customer.livekit.example",
            "/twirp/livekit.RoomService/DeleteRoom",
        ),
        (
            _PUBLIC_IP,
            443,
            "customer.livekit.example",
            "/twirp/livekit.RoomService/ListRooms",
        ),
    ]


def test_cleanup_livekit_rooms_maps_dns_miss_and_timeout_to_unreachable(monkeypatch):
    secrets = {
        "LIVEKIT_URL": "wss://customer.livekit.example",
        "LIVEKIT_API_KEY": "lk-key",
        "LIVEKIT_API_SECRET": "lk-secret",
    }

    def gai_fail(*_args, **_kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "temporary failure")

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", gai_fail)
    with pytest.raises(requests.ConnectionError):
        cleanup_livekit_rooms(
            room_prefixes=("harness-12345678-",),
            url=secrets["LIVEKIT_URL"],
            api_key="lk-key",
            api_secret="lk-secret",
        )
    with patch.object(harness_cancel, "_job_secrets", return_value=secrets):
        assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.UNREACHABLE

    def timeout_fetch(*_args, **_kwargs):
        raise TimeoutError("deadline exceeded")

    monkeypatch.setattr("simulate.services.phone_telephony.safe_fetch", timeout_fetch)
    with pytest.raises(requests.Timeout):
        cleanup_livekit_rooms(
            room_prefixes=("harness-12345678-",),
            url=secrets["LIVEKIT_URL"],
            api_key="lk-key",
            api_secret="lk-secret",
        )
    with patch.object(harness_cancel, "_job_secrets", return_value=secrets):
        assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.UNREACHABLE
