"""SSRF and DNS-rebinding pinned-IP tests for model_serving audio download."""

from __future__ import annotations

import socket
from unittest.mock import MagicMock, patch

import pytest
from app.utils.utils import (
    AudioFetchBlockedError,
    _fetch_pinned_once,
    _is_public_ip,
    download_audio_from_url,
)


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.5",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "100.100.100.200",
        "168.63.129.16",
        "0.0.0.0",
        "::1",
        "::ffff:169.254.169.254",
        "::ffff:127.0.0.1",
        "64:ff9b::169.254.169.254",
        "64:ff9b:1::1",
        "fe80::1",
        "fc00::1",
        "fd00:ec2::254",
    ],
)
def test_non_public_ips_rejected(ip: str):
    assert _is_public_ip(ip) is False


@pytest.mark.parametrize(
    "ip", ["93.184.216.34", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"]
)
def test_public_ips_accepted(ip: str):
    assert _is_public_ip(ip) is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/audio.mp3",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/secret",
        "http://user:pass@93.184.216.34/audio.mp3",
    ],
)
def test_download_audio_blocks_unsafe_urls_immediately_without_retry(bad_url: str):
    with patch("app.utils.utils.time.sleep") as mock_sleep:
        with pytest.raises(AudioFetchBlockedError):
            download_audio_from_url(bad_url, max_retries=5)
    mock_sleep.assert_not_called()


def test_dns_rebinding_single_resolution_pins_validated_ip_and_sni():
    """DNS is resolved exactly once per hop and TCP connects to the pinned IP, never re-resolving."""
    dns_calls = 0

    def fake_getaddrinfo(host, port, type=0):
        nonlocal dns_calls
        dns_calls += 1
        if dns_calls == 1:
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("93.184.216.34", port),
                )
            ]
        # Second lookup simulates DNS rebinding to cloud metadata!
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("169.254.169.254", port),
            )
        ]

    created_pools = []

    class FakeResponse:
        status = 200
        headers = {"Content-Type": "audio/mpeg"}

        def stream(self, _amt):
            yield b"fake-audio-bytes"

        def release_conn(self):
            pass

    class FakeHTTPSPool:
        def __init__(self, **kwargs):
            created_pools.append(kwargs)
            self.requests = []

        def request(self, method, path, headers=None, **kwargs):
            self.requests.append((method, path, headers, kwargs))
            return FakeResponse()

        def close(self):
            pass

    with (
        patch("app.utils.utils.socket.getaddrinfo", side_effect=fake_getaddrinfo),
        patch("app.utils.utils.urllib3.HTTPSConnectionPool", FakeHTTPSPool),
    ):
        status, resp_headers, body = _fetch_pinned_once(
            "https://rebind.example.test/clip.mp3?v=1",
            headers={"User-Agent": "test"},
            timeout=10,
        )

    assert dns_calls == 1, "Must resolve DNS once and pin IP (no rebinding TOCTOU)"
    assert status == 200
    assert body == b"fake-audio-bytes"
    assert resp_headers["Content-Type"] == "audio/mpeg"
    assert len(created_pools) == 1
    assert created_pools[0]["host"] == "93.184.216.34"
    assert created_pools[0]["server_hostname"] == "rebind.example.test"
    assert created_pools[0]["assert_hostname"] == "rebind.example.test"


def test_redirect_to_internal_metadata_is_blocked():
    """A 302 redirect from a public host to 169.254.169.254 must be blocked on hop 2."""

    def fake_getaddrinfo(host, port, type=0):
        if host == "public.example.test":
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("93.184.216.34", port),
                )
            ]
        raise AssertionError(f"Unexpected DNS lookup for {host}")

    class RedirectResp:
        status = 302
        headers = {"Location": "http://169.254.169.254/latest/meta-data/"}

        def release_conn(self):
            pass

    fake_pool = MagicMock()
    fake_pool.request.return_value = RedirectResp()

    with (
        patch("app.utils.utils.socket.getaddrinfo", side_effect=fake_getaddrinfo),
        patch("app.utils.utils.urllib3.HTTPConnectionPool", return_value=fake_pool),
    ):
        with pytest.raises(AudioFetchBlockedError):
            download_audio_from_url(
                "http://public.example.test/redirect.mp3", max_retries=3
            )
    assert fake_pool.request.call_count == 1
