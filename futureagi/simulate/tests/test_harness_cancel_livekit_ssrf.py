"""SSRF and redirect-guard tests for hosted-harness LiveKit cancel cleanup."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from simulate.services import harness_cancel
from simulate.services.harness_cancel import ProviderCalls, provider_calls
from simulate.services.phone_telephony import cleanup_livekit_rooms
from tfc.utils.ssrf_guard import SsrfBlocked

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]

_LIVEKIT_AGENT = {"connector": "livekit", "config": {"agent_name": "front-desk"}}


def _fake_job():
    return SimpleNamespace(
        id=uuid.UUID("12345678-1234-1234-1234-123456789abc"),
        payload={"agent": _LIVEKIT_AGENT},
    )


def _secrets(url: str) -> dict[str, str]:
    return {
        "LIVEKIT_URL": url,
        "LIVEKIT_API_KEY": "lk-test-key",
        "LIVEKIT_API_SECRET": "lk-test-secret",
    }


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:7880",
        "https://127.0.0.1/livekit",
        "wss://localhost:7880",
        "wss://[::1]:7880",
        "https://10.0.0.12",
        "https://172.16.10.5",
        "https://192.168.1.25",
        "http://169.254.169.254",
        "http://169.254.169.254/latest/meta-data",
        "https://metadata.google.internal",
        "file:///etc/passwd",
    ],
)
def test_blocked_livekit_urls_refused_with_zero_http_requests(monkeypatch, blocked_url):
    http_calls = []

    def fail_if_called(*args, **kwargs):
        http_calls.append((args, kwargs))
        raise AssertionError(
            "HTTP transport must not be called for blocked LiveKit URLs"
        )

    monkeypatch.setattr(
        "simulate.services.phone_telephony.requests.post", fail_if_called
    )
    monkeypatch.setattr("simulate.services.phone_telephony.safe_fetch", fail_if_called)
    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.safe_fetch", fail_if_called
    )

    with (
        patch.object(
            harness_cancel, "_job_secrets", return_value=_secrets(blocked_url)
        ),
        capture_logs() as logs,
    ):
        outcome = provider_calls(_fake_job())

    assert outcome is ProviderCalls.UNREACHABLE
    assert http_calls == []
    assert blocked_url not in str(logs)
    assert "169.254.169.254" not in str(logs)
    assert "127.0.0.1" not in str(logs)


@pytest.mark.parametrize("resolved_ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254"])
def test_hostname_resolving_to_private_or_metadata_ip_is_refused(
    monkeypatch, resolved_ip
):
    http_calls = []

    def fail_if_called(*args, **kwargs):
        http_calls.append((args, kwargs))
        raise AssertionError(
            "HTTP transport must not be called when DNS resolves privately"
        )

    monkeypatch.setattr(
        "simulate.services.phone_telephony.requests.post", fail_if_called
    )
    monkeypatch.setattr("simulate.services.phone_telephony.safe_fetch", fail_if_called)
    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.safe_fetch", fail_if_called
    )
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", (resolved_ip, port or 443))],
    )

    with (
        patch.object(
            harness_cancel,
            "_job_secrets",
            return_value=_secrets("wss://rebind-check.livekit.example"),
        ),
        capture_logs() as logs,
    ):
        outcome = provider_calls(_fake_job())

    assert outcome is ProviderCalls.UNREACHABLE
    assert http_calls == []
    assert "rebind-check.livekit.example" not in str(logs)
    assert resolved_ip not in str(logs)


def test_redirect_to_metadata_endpoint_refused_and_never_followed(monkeypatch):
    seen_calls = []
    redirect_target = "http://169.254.169.254/latest/meta-data"

    def fake_fetch(url, **kwargs):
        seen_calls.append((url, kwargs.get("follow_redirects")))
        if "169.254.169.254" in url:
            raise AssertionError("Redirect target must never be requested")
        return SimpleNamespace(
            status_code=302,
            headers={"Location": redirect_target},
            content=b"",
        )

    def never_post(*_args, **_kwargs):
        raise AssertionError(
            "Unguarded requests.post must not be called for customer URLs"
        )

    monkeypatch.setattr("simulate.services.phone_telephony.requests.post", never_post)
    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.safe_fetch", fake_fetch
    )
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )

    with (
        patch.object(
            harness_cancel,
            "_job_secrets",
            return_value=_secrets("wss://public.livekit.example"),
        ),
        capture_logs() as logs,
    ):
        outcome = provider_calls(_fake_job())

    assert outcome is ProviderCalls.UNREACHABLE
    assert len(seen_calls) == 1
    assert seen_calls[0][1] is False
    assert redirect_target not in str(logs)
    assert "public.livekit.example" not in str(logs)
    assert all(
        entry.get("event") == "hosted_harness_cancel_provider_unreachable"
        and entry.get("error") == "HTTPError"
        for entry in logs
    )


def test_valid_public_non_redirecting_livekit_url_succeeds(monkeypatch):
    seen_calls = []
    active_rooms = {"harness-12345678-room-1"}

    def fake_fetch(url, **kwargs):
        follow_redirects = kwargs.get("follow_redirects")
        seen_calls.append((url, follow_redirects))
        assert follow_redirects is False
        if url.endswith("/DeleteRoom"):
            active_rooms.discard(json.loads(kwargs["body"])["room"])
            payload = {}
        else:
            payload = {"rooms": [{"name": name} for name in sorted(active_rooms)]}
        return SimpleNamespace(
            status_code=200,
            headers={},
            content=json.dumps(payload).encode("utf-8"),
        )

    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.safe_fetch", fake_fetch
    )
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )

    with patch.object(
        harness_cancel,
        "_job_secrets",
        return_value=_secrets("wss://public.livekit.example"),
    ):
        outcome = provider_calls(_fake_job())

    assert outcome is ProviderCalls.ENDED
    assert [call[0].rsplit("/", 1)[-1] for call in seen_calls] == [
        "ListRooms",
        "DeleteRoom",
        "ListRooms",
    ]
    assert all(follow is False for _, follow in seen_calls)


def test_non_customer_livekit_cleanup_blocks_private_urls_and_redirects(monkeypatch):
    monkeypatch.setattr(
        "simulate.services.phone_telephony.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )
    with pytest.raises(SsrfBlocked):
        cleanup_livekit_rooms(
            room_prefixes=("hosted-1-",),
            url="http://127.0.0.1:7880",
            api_key="lk-test-key",
            api_secret="lk-test-secret",
        )

    seen_calls = []

    def fake_post(url, *, headers, json, timeout, allow_redirects=True):
        del headers, json, timeout
        seen_calls.append((url, allow_redirects))
        return SimpleNamespace(
            status_code=302,
            headers={"Location": "http://169.254.169.254/latest/meta-data"},
            content=b"",
        )

    monkeypatch.setattr("simulate.services.phone_telephony.requests.post", fake_post)
    with pytest.raises(SsrfBlocked, match="redirected"):
        cleanup_livekit_rooms(
            room_prefixes=("hosted-1-",),
            url="wss://platform.livekit.example",
            api_key="lk-test-key",
            api_secret="lk-test-secret",
        )
    assert seen_calls == [
        ("https://platform.livekit.example/twirp/livekit.RoomService/ListRooms", False)
    ]
