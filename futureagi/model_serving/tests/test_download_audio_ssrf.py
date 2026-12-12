"""SSRF and DNS-rebinding pinned-IP tests for model_serving audio download."""

from __future__ import annotations

import socket
from unittest.mock import MagicMock, patch

import pytest
import urllib3
from app.utils import outbound_guard, utils
from app.utils.outbound_guard import IPClass, SsrfBlocked, classify_ip
from app.utils.utils import (
    AudioFetchBlockedError,
    _fetch_pinned_once,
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
    assert classify_ip(ip) is not IPClass.PUBLIC


@pytest.mark.parametrize(
    "ip", ["93.184.216.34", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"]
)
def test_public_ips_accepted(ip: str):
    assert classify_ip(ip) is IPClass.PUBLIC


def test_audio_download_keeps_the_100_mib_cap_and_200_second_budget():
    seen = {}

    def capture(url, *, headers, timeout, max_bytes, deadline):
        seen.update(timeout=timeout, max_bytes=max_bytes, deadline=deadline)
        raise SsrfBlocked("stop after the first attempt")

    start = outbound_guard._monotonic()
    with patch.object(utils, "_fetch_pinned_once", side_effect=capture):
        with pytest.raises(SsrfBlocked):
            download_audio_from_url("https://public.example.test/long.wav")

    assert outbound_guard.MAX_AUDIO_FILE_SIZE == 100 * 1024 * 1024
    assert seen["max_bytes"] == 100 * 1024 * 1024
    assert seen["timeout"] == pytest.approx(200.0, abs=1.0)
    assert seen["deadline"] - start >= 199.0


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


def _addrinfo(ip: str) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 0))]


def test_dns_rebinding_single_resolution_pins_validated_ip_and_sni():
    """DNS is resolved exactly once per hop and TCP connects to the pinned IP, never re-resolving."""
    dns_calls = 0

    def fake_getaddrinfo(host, *args, **kwargs):
        nonlocal dns_calls
        if host != "rebind.example.test":
            # Storage-endpoint lookups find nothing in this test.
            raise socket.gaierror(f"synthetic unknown host: {host}")
        dns_calls += 1
        if dns_calls == 1:
            return _addrinfo("93.184.216.34")
        # Second lookup simulates DNS rebinding to cloud metadata!
        return _addrinfo("169.254.169.254")

    upstream = MagicMock()
    upstream.status = 200
    upstream.headers = urllib3.HTTPHeaderDict({"Content-Type": "audio/mpeg"})
    upstream.stream.return_value = iter([b"fake-audio-bytes"])

    with (
        patch(
            "app.utils.outbound_guard.socket.getaddrinfo",
            side_effect=fake_getaddrinfo,
        ),
        patch("app.utils.outbound_guard._open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.return_value = upstream
        status, resp_headers, body = _fetch_pinned_once(
            "https://rebind.example.test/clip.mp3?v=1",
            headers={"User-Agent": "test"},
            timeout=10,
        )

    assert dns_calls == 1, "Must resolve DNS once and pin IP (no rebinding TOCTOU)"
    assert status == 200
    assert body == b"fake-audio-bytes"
    assert resp_headers["Content-Type"] == "audio/mpeg"
    assert open_pool.call_count == 1
    scheme, pinned_ip, tls_host, port, _timeout = open_pool.call_args.args
    assert (scheme, pinned_ip, tls_host, port) == (
        "https",
        "93.184.216.34",
        "rebind.example.test",
        443,
    )
    request = open_pool.return_value.request
    assert request.call_args.args == ("GET", "/clip.mp3?v=1")
    assert request.call_args.kwargs["headers"]["Host"] == "rebind.example.test"
    assert request.call_args.kwargs["redirect"] is False


def test_redirect_to_internal_metadata_is_blocked():
    """A 302 redirect from a public host to 169.254.169.254 must be blocked on hop 2."""

    def fake_getaddrinfo(host, *args, **kwargs):
        if host == "public.example.test":
            return _addrinfo("93.184.216.34")
        if host == "169.254.169.254":
            return _addrinfo(host)
        raise socket.gaierror(f"synthetic unknown host: {host}")

    redirect = MagicMock()
    redirect.status = 302
    redirect.headers = urllib3.HTTPHeaderDict(
        {"Location": "http://169.254.169.254/latest/meta-data/"}
    )

    with (
        patch(
            "app.utils.outbound_guard.socket.getaddrinfo",
            side_effect=fake_getaddrinfo,
        ),
        patch("app.utils.outbound_guard._open_pinned_pool") as open_pool,
        patch("app.utils.utils.time.sleep") as mock_sleep,
    ):
        open_pool.return_value.request.return_value = redirect
        with pytest.raises(AudioFetchBlockedError):
            download_audio_from_url(
                "http://public.example.test/redirect.mp3", max_retries=3
            )
    assert open_pool.return_value.request.call_count == 1
    mock_sleep.assert_not_called()
