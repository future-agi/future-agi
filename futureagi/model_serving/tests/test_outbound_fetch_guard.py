"""Outbound address checks and storage-address refusal in model serving.

All hostnames, IP addresses, and payloads are synthetic; no network I/O or
model weight downloads occur.
"""

import gzip
import importlib.util
import io
import ipaddress
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
import urllib3
from app.servable_models import embedding_models
from app.servable_models.embedding_models import (
    AudioEmbeddingModel,
    ImageEmbeddingModel,
    ImageTextEmbeddingModel,
)
from app.utils import outbound_guard, utils
from app.utils.outbound_guard import (
    BodyTooLarge,
    FetchError,
    IPClass,
    SsrfBlocked,
    classify_ip,
    safe_fetch,
    storage_endpoint_address,
)
from PIL import Image

STORAGE_IP = "93.184.216.34"
PUBLIC_IP = "8.8.8.8"
OTHER_PUBLIC_IP = "1.1.1.1"

SYNTHETIC_DNS: dict[str, list[str]] = {
    "files.example.test": [STORAGE_IP],
    "cdn.example.test": [STORAGE_IP],
    "storage.example.test": [STORAGE_IP],
    "alias.example.test": [STORAGE_IP],
    "public.example.test": [PUBLIC_IP],
    "other.example.test": [OTHER_PUBLIC_IP],
    "dual.example.test": [PUBLIC_IP, "10.0.0.5"],
    "s3.us-east-1.amazonaws.com": [STORAGE_IP],
    "storage.googleapis.com": [STORAGE_IP],
}


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(12, 34, 56)).save(buf, format="PNG")
    return buf.getvalue()


PNG_BYTES = _tiny_png_bytes()
AUDIO_BYTES = b"ID3-synthetic-mp3-bytes"


def _synthetic_getaddrinfo(host: str, *args, **kwargs) -> list[tuple]:
    """Resolve synthetic test hosts and IP literals without touching DNS."""
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
        ips = [addr]
    except ValueError:
        if host not in SYNTHETIC_DNS:
            raise socket.gaierror(f"synthetic unknown host: {host}") from None
        ips = [ipaddress.ip_address(ip) for ip in SYNTHETIC_DNS[host]]
    results: list[tuple] = []
    for addr in ips:
        if addr.version == 6:
            sockaddr: tuple = (str(addr), 0, 0, 0)
            results.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", sockaddr))
        else:
            sockaddr = (str(addr), 0)
            results.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", sockaddr))
    return results


def _fake_upstream(
    status: int,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> Mock:
    response = Mock()
    response.status = status
    response.headers = urllib3.HTTPHeaderDict(headers or {})

    def _stream(_size: int = 65536, decode_content: bool = True):
        return iter([body] if body else [])

    response.stream.side_effect = _stream
    return response


class _CountingBytesIO(io.BytesIO):
    """BytesIO that records total bytes read even after the stream is closed."""

    def __init__(self, initial_bytes: bytes) -> None:
        super().__init__(initial_bytes)
        self.bytes_read = 0

    def read(self, size: int | None = -1) -> bytes:
        data = super().read(size)
        self.bytes_read += len(data)
        return data

    def read1(self, size: int | None = -1) -> bytes:
        data = super().read1(size)
        self.bytes_read += len(data)
        return data

    def readinto(self, buffer) -> int:
        count = super().readinto(buffer)
        self.bytes_read += count
        return count


@pytest.fixture
def guarded_network(monkeypatch):
    """Patch DNS and pinned pools; forbid any plain requests/urllib3 fallback."""
    for name in ("S3_ENDPOINT", "S3_ENDPOINT_URL", "S3_SECURE", "STORAGE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MINIO_URL", "https://files.example.test")

    def forbid_unpinned(*args, **kwargs):
        raise AssertionError("Plain unpinned HTTP transport must not be called")

    monkeypatch.setattr(requests.Session, "request", forbid_unpinned)
    monkeypatch.setattr(
        urllib3.connectionpool.HTTPConnectionPool, "urlopen", forbid_unpinned
    )
    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", _synthetic_getaddrinfo)

    with (
        patch.object(outbound_guard, "_open_pinned_pool") as open_pool,
        patch.object(utils.time, "sleep") as sleep_mock,
    ):
        open_pool.return_value.request.return_value = _fake_upstream(
            200, PNG_BYTES, {"Content-Type": "image/png"}
        )
        yield SimpleNamespace(open_pool=open_pool, sleep=sleep_mock)


REFUSED_URLS = [
    # Loopback, private, CGNAT, link-local / cloud metadata
    "http://127.0.0.1/media.bin",
    "http://[::1]/media.bin",
    "http://10.0.0.5/media.bin",
    "http://172.16.0.1/media.bin",
    "http://192.168.1.1/media.bin",
    "http://100.64.0.1/media.bin",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.100.100.200/latest/meta-data/",
    "http://168.63.129.16/machine",
    "http://[fd00:ec2::254]/latest/meta-data/",
    "http://[fd00:c1::a9fe:a9fe]/opc/v2/instance/",
    "http://[fd20:ce::254]/computeMetadata/v1/",
    # Embedded IPv4-in-IPv6 forms
    "http://[::ffff:169.254.169.254]/latest/meta-data/",
    "http://[::ffff:127.0.0.1]/media.bin",
    "http://[64:ff9b::a9fe:a9fe]/latest/meta-data/",
    "http://[64:ff9b:1::a00:5]/media.bin",
    "http://[2002:7f00:1::]/media.bin",
    "http://[::7f00:1]/media.bin",
    # Metadata hostnames
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://instance-data.ec2.internal/latest/meta-data/",
    # Dual-homed host with one private record
    "https://dual.example.test/media.bin",
    # Malformed / disallowed URL components
    "https://user:pass@public.example.test/media.bin",
    "https://public.example.test:0/media.bin",
    "https://public.example.test:65536/media.bin",
    "https://public.example.test/media.bin\r\nX-Test: 1",
    "https://public.example.test\\evil/media.bin",
    # Configured storage endpoint address via name, alias, IP, and IPv6 spellings
    "https://files.example.test/bucket/secret.bin",
    "https://cdn.example.test/bucket/secret.bin",
    f"https://{STORAGE_IP}/bucket/secret.bin",
    f"https://[::ffff:{STORAGE_IP}]/bucket/secret.bin",
    "https://[64:ff9b::5db8:d822]/bucket/secret.bin",
    "https://[2002:5db8:d822::1]/bucket/secret.bin",
]


@pytest.mark.parametrize("url", REFUSED_URLS)
def test_image_embedding_refuses_blocked_and_storage_urls(guarded_network, url):
    model = ImageEmbeddingModel.__new__(ImageEmbeddingModel)
    with pytest.raises(SsrfBlocked):
        model.preprocess(url)
    guarded_network.open_pool.assert_not_called()


@pytest.mark.parametrize("url", REFUSED_URLS)
def test_image_text_embedding_refuses_blocked_and_storage_urls(guarded_network, url):
    model = ImageTextEmbeddingModel.__new__(ImageTextEmbeddingModel)
    with pytest.raises(SsrfBlocked):
        model.preprocess(url)
    guarded_network.open_pool.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        *REFUSED_URLS,
        "file:///etc/passwd",
        "ftp://public.example.test/audio.mp3",
        "HTTP://169.254.169.254/latest/meta-data/",
    ],
)
def test_audio_embedding_refuses_blocked_and_storage_urls_without_retrying(
    guarded_network, url
):
    model = AudioEmbeddingModel.__new__(AudioEmbeddingModel)
    with pytest.raises(SsrfBlocked):
        model.open_audio_from_url(url)
    guarded_network.open_pool.assert_not_called()
    guarded_network.sleep.assert_not_called()


@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal.png",
        "https://cdn.example.test/bucket/secret.png",
        "file:///etc/passwd",
    ],
)
def test_redirects_to_refused_or_storage_addresses_are_blocked(
    guarded_network, redirect_target
):
    guarded_network.open_pool.return_value.request.return_value = _fake_upstream(
        302, headers={"Location": redirect_target}
    )

    image_model = ImageEmbeddingModel.__new__(ImageEmbeddingModel)
    with pytest.raises(SsrfBlocked):
        image_model.preprocess("https://public.example.test/start.png")
    assert guarded_network.open_pool.call_count == 1

    guarded_network.open_pool.reset_mock()
    audio_model = AudioEmbeddingModel.__new__(AudioEmbeddingModel)
    with pytest.raises(SsrfBlocked):
        audio_model.open_audio_from_url("https://public.example.test/start.mp3")
    assert guarded_network.open_pool.call_count == 1
    guarded_network.sleep.assert_not_called()


def test_public_image_urls_fetch_via_pinned_pool(guarded_network):
    image_model = ImageEmbeddingModel.__new__(ImageEmbeddingModel)
    img = image_model.preprocess("https://public.example.test/cat.png")
    assert isinstance(img, Image.Image)
    assert img.size == (2, 2)

    scheme, pinned_ip, host, port, timeout = guarded_network.open_pool.call_args.args
    assert (scheme, pinned_ip, host, port, timeout) == (
        "https",
        PUBLIC_IP,
        "public.example.test",
        443,
        10,
    )
    request_kwargs = guarded_network.open_pool.return_value.request.call_args.kwargs
    req_headers = request_kwargs["headers"]
    assert request_kwargs["redirect"] is False
    assert request_kwargs["preload_content"] is False
    assert req_headers["Host"] == "public.example.test"
    assert req_headers["Accept-Encoding"] == "identity"
    assert "User-Agent" in req_headers

    guarded_network.open_pool.reset_mock()
    multimodal = ImageTextEmbeddingModel.__new__(ImageTextEmbeddingModel)
    result = multimodal.preprocess("https://cdn.example.test:8443/cat.png")
    assert result["type"] == "image"
    assert isinstance(result["data"], Image.Image)
    guarded_network.open_pool.assert_called_once()


def test_public_audio_url_fetches_via_pinned_pool(guarded_network, monkeypatch):
    guarded_network.open_pool.return_value.request.return_value = _fake_upstream(
        200, AUDIO_BYTES, {"Content-Type": "audio/mpeg"}
    )
    fake_container = Mock()
    fake_container.format.name = "mp3"
    monkeypatch.setattr(utils.av, "open", lambda _buf: fake_container)
    monkeypatch.setattr(
        embedding_models.librosa, "load", lambda _buf, sr=16000: ([0.1, 0.2], sr)
    )

    audio_model = AudioEmbeddingModel.__new__(AudioEmbeddingModel)
    audio_url = "https://public.example.test/a.mp3"
    waveform, sr = audio_model.open_audio_from_url(audio_url)
    assert waveform == [0.1, 0.2]
    assert sr == 16000
    scheme, pinned_ip, host, port, _timeout = guarded_network.open_pool.call_args.args
    assert (scheme, pinned_ip, host, port) == (
        "https",
        PUBLIC_IP,
        "public.example.test",
        443,
    )


def test_audio_download_retries_transient_error(guarded_network, monkeypatch):
    fake_container = Mock()
    fake_container.format.name = "mp3"
    monkeypatch.setattr(utils.av, "open", lambda _buf: fake_container)

    attempts = [
        urllib3.exceptions.HTTPError("connection reset"),
        _fake_upstream(200, AUDIO_BYTES, {"Content-Type": "audio/mpeg"}),
    ]
    guarded_network.open_pool.return_value.request.side_effect = attempts

    data = utils.download_audio_from_url(
        "https://public.example.test/a.mp3", max_retries=2, timeout=5
    )
    assert data == AUDIO_BYTES
    assert guarded_network.open_pool.call_count == 2
    guarded_network.sleep.assert_called_once_with(1)


def test_storage_endpoint_s3_port_and_shared_provider_rules(
    guarded_network, monkeypatch
):
    monkeypatch.delenv("MINIO_URL", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "storage.example.test:9000")

    with pytest.raises(SsrfBlocked) as http_exc:
        safe_fetch("http://alias.example.test:9000/bucket/obj")
    assert str(http_exc.value) == outbound_guard._BLOCKED_URL_MESSAGE
    with pytest.raises(SsrfBlocked) as https_exc:
        safe_fetch("https://alias.example.test:9000/bucket/obj")
    assert str(https_exc.value) == outbound_guard._BLOCKED_URL_MESSAGE
    assert not storage_endpoint_address(STORAGE_IP, 8443)
    guarded_network.open_pool.assert_not_called()

    # Shared cloud storage hosts are not blocked by IP address alone.
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://s3.us-east-1.amazonaws.com")
    assert not storage_endpoint_address(STORAGE_IP, 443)
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://storage.googleapis.com")
    assert not storage_endpoint_address(STORAGE_IP, 443)


def test_cross_origin_redirect_strips_sensitive_headers(guarded_network):
    guarded_network.open_pool.return_value.request.side_effect = [
        _fake_upstream(302, headers={"Location": "https://other.example.test/a.png"}),
        _fake_upstream(200, PNG_BYTES, {"Content-Type": "image/png"}),
    ]

    response = safe_fetch(
        "https://public.example.test/start.png",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "sid=1",
            "Proxy-Authorization": "Basic abc",
            "User-Agent": "TestAgent",
        },
    )
    assert response.status_code == 200
    second_call = guarded_network.open_pool.return_value.request.call_args_list[1]
    second_headers = second_call.kwargs["headers"]
    assert "Authorization" not in second_headers
    assert "Cookie" not in second_headers
    assert "Proxy-Authorization" not in second_headers
    assert second_headers["User-Agent"] == "TestAgent"
    assert second_headers["Host"] == "other.example.test"


def test_body_size_cap_raises_without_retrying(guarded_network):
    guarded_network.open_pool.return_value.request.return_value = _fake_upstream(
        200, b"0123456789"
    )
    with pytest.raises(BodyTooLarge):
        safe_fetch("https://public.example.test/big.bin", max_bytes=4)


def test_transport_error_wraps_as_fetch_error(guarded_network):
    request_mock = guarded_network.open_pool.return_value.request
    request_mock.side_effect = urllib3.exceptions.HTTPError("boom")
    with pytest.raises(FetchError) as exc_info:
        safe_fetch("https://public.example.test/fail.bin")
    assert str(exc_info.value) == outbound_guard._FETCH_FAILED_MESSAGE
    assert "boom" not in str(exc_info.value)


@pytest.mark.parametrize(
    "content_encoding",
    ["gzip", "gzip, gzip", "deflate", "identity, gzip"],
)
def test_encoded_responses_refused_before_streaming(guarded_network, content_encoding):
    upstream = _fake_upstream(200, PNG_BYTES, {"Content-Encoding": content_encoding})
    guarded_network.open_pool.return_value.request.return_value = upstream

    with pytest.raises(SsrfBlocked) as exc_info:
        safe_fetch("https://public.example.test/img.png")

    assert str(exc_info.value) == outbound_guard._BLOCKED_URL_MESSAGE
    upstream.stream.assert_not_called()


@pytest.mark.parametrize(
    ("content_encoding", "compressed"),
    [
        ("gzip", gzip.compress(b"a" * 4096, mtime=0)),
        ("gzip, gzip", gzip.compress(gzip.compress(b"a" * 4096, mtime=0), mtime=0)),
    ],
)
def test_real_urllib3_gzip_response_refused_without_inflating(
    guarded_network, content_encoding, compressed
):
    max_bytes = 128
    assert len(compressed) < max_bytes
    raw = _CountingBytesIO(compressed)
    upstream = urllib3.HTTPResponse(
        body=raw,
        headers={"Content-Encoding": content_encoding},
        status=200,
        preload_content=False,
    )
    guarded_network.open_pool.return_value.request.return_value = upstream

    with pytest.raises(SsrfBlocked):
        safe_fetch("https://public.example.test/bomb.bin", max_bytes=max_bytes)

    assert raw.bytes_read == 0


@pytest.mark.parametrize(
    "headers",
    [{}, {"Content-Encoding": "identity"}, {"Content-Encoding": "IDENTITY"}],
)
def test_identity_and_unencoded_urllib3_responses_succeed(guarded_network, headers):
    upstream = urllib3.HTTPResponse(
        body=io.BytesIO(PNG_BYTES),
        headers=headers,
        status=200,
        preload_content=False,
    )
    guarded_network.open_pool.return_value.request.return_value = upstream

    response = safe_fetch("https://public.example.test/ok.png")

    assert response.status_code == 200
    assert response.content == PNG_BYTES


def test_audio_download_does_not_retry_encoded_response(guarded_network):
    upstream = _fake_upstream(200, AUDIO_BYTES, {"Content-Encoding": "gzip"})
    guarded_network.open_pool.return_value.request.return_value = upstream

    with pytest.raises(SsrfBlocked):
        utils.download_audio_from_url("https://public.example.test/a.mp3")

    assert guarded_network.open_pool.call_count == 1
    upstream.stream.assert_not_called()
    guarded_network.sleep.assert_not_called()


def test_trickling_body_raises_at_budget_with_fake_clock(guarded_network, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(outbound_guard, "_monotonic", lambda: clock[0])
    chunks_yielded: list[bytes] = []

    def trickling_stream(_size: int = 65536, decode_content: bool = True):
        assert decode_content is False
        for _ in range(10):
            clock[0] += 0.6
            chunk = b"x"
            chunks_yielded.append(chunk)
            yield chunk

    upstream = _fake_upstream(200)
    upstream.stream.side_effect = trickling_stream
    guarded_network.open_pool.return_value.request.return_value = upstream

    with pytest.raises(TimeoutError):
        safe_fetch(
            "https://public.example.test/drip.bin",
            timeout=10.0,
            total_timeout=1.5,
        )

    assert len(chunks_yielded) == 3


def test_deadline_reader_tightens_socket_timeout_and_stops_at_budget(monkeypatch):
    clock = [50.0]
    monkeypatch.setattr(outbound_guard, "_monotonic", lambda: clock[0])
    raw = io.BytesIO(b"abcdef")
    sock = Mock()
    sock.gettimeout.return_value = 10.0
    sock.makefile.return_value = raw

    reader = outbound_guard._DeadlineReader(sock, deadline=51.0)
    buf = bytearray(2)
    clock[0] = 50.4
    assert reader.readinto(buf) == 2
    assert bytes(buf) == b"ab"
    sock.settimeout.assert_called_once_with(pytest.approx(0.6))

    clock[0] = 51.0
    with pytest.raises(TimeoutError):
        reader.readinto(buf)


def test_audio_retries_stop_once_budget_is_spent_with_fake_clock(
    guarded_network, monkeypatch
):
    clock = [100.0]
    monkeypatch.setattr(outbound_guard, "_monotonic", lambda: clock[0])
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(utils.time, "sleep", fake_sleep)

    def slow_503(*args, **kwargs):
        clock[0] += 0.5
        return _fake_upstream(503)

    guarded_network.open_pool.return_value.request.side_effect = slow_503

    with pytest.raises(TimeoutError):
        utils.download_audio_from_url(
            "https://public.example.test/a.mp3",
            max_retries=5,
            timeout=10.0,
            total_timeout=3.5,
        )

    assert guarded_network.open_pool.call_count == 2
    assert sleeps == [1]
    assert clock[0] <= 103.5


def test_audio_stops_immediately_when_single_attempt_spends_budget(
    guarded_network, monkeypatch
):
    clock = [200.0]
    monkeypatch.setattr(outbound_guard, "_monotonic", lambda: clock[0])
    sleeps: list[float] = []
    monkeypatch.setattr(utils.time, "sleep", sleeps.append)

    def slow_error(*args, **kwargs):
        clock[0] += 5.0
        raise urllib3.exceptions.HTTPError("read timed out")

    guarded_network.open_pool.return_value.request.side_effect = slow_error

    with pytest.raises(TimeoutError):
        utils.download_audio_from_url(
            "https://public.example.test/a.mp3",
            max_retries=5,
            timeout=10.0,
            total_timeout=3.0,
        )

    assert guarded_network.open_pool.call_count == 1
    assert sleeps == []


def test_slow_dns_lookup_is_cut_off_at_deadline(monkeypatch):
    release = threading.Event()
    finished = threading.Event()

    def slow_getaddrinfo(host: str, *args, **kwargs):
        try:
            release.wait(2.0)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 0))]
        finally:
            finished.set()

    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", slow_getaddrinfo)
    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        patch.object(outbound_guard, "_open_pinned_pool") as open_pool,
    ):
        monkeypatch.setattr(outbound_guard, "_RESOLVERS", executor)
        monkeypatch.setattr(
            outbound_guard, "_RESOLVER_SLOTS", threading.BoundedSemaphore(1)
        )
        started = time.monotonic()
        try:
            with pytest.raises(TimeoutError):
                safe_fetch(
                    "https://public.example.test/cat.png",
                    timeout=5.0,
                    total_timeout=0.05,
                )
            assert time.monotonic() - started < 0.5
        finally:
            release.set()
            assert finished.wait(1.0)
        open_pool.assert_not_called()


def test_slow_storage_endpoint_dns_lookup_is_cut_off_at_deadline(monkeypatch):
    for name in ("S3_ENDPOINT", "S3_ENDPOINT_URL", "S3_SECURE", "STORAGE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MINIO_URL", "https://files.example.test")
    release = threading.Event()
    finished = threading.Event()

    def slow_storage_getaddrinfo(host: str, *args, **kwargs):
        if host == "files.example.test":
            try:
                release.wait(2.0)
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (STORAGE_IP, 0))]
            finally:
                finished.set()
        return _synthetic_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", slow_storage_getaddrinfo)
    with (
        ThreadPoolExecutor(max_workers=1) as executor,
        patch.object(outbound_guard, "_open_pinned_pool") as open_pool,
    ):
        monkeypatch.setattr(outbound_guard, "_RESOLVERS", executor)
        monkeypatch.setattr(
            outbound_guard, "_RESOLVER_SLOTS", threading.BoundedSemaphore(1)
        )
        started = time.monotonic()
        try:
            with pytest.raises(TimeoutError):
                safe_fetch(
                    "https://public.example.test/cat.png",
                    timeout=5.0,
                    total_timeout=0.05,
                )
            assert time.monotonic() - started < 0.5
        finally:
            release.set()
            assert finished.wait(1.0)
        open_pool.assert_not_called()


def test_slow_dns_lookup_cut_off_with_fake_clock(guarded_network, monkeypatch):
    clock = [300.0]
    monkeypatch.setattr(outbound_guard, "_monotonic", lambda: clock[0])

    def clock_advancing_lookup(host: str, *args, **kwargs):
        clock[0] += 5.0
        return _synthetic_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", clock_advancing_lookup)
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(outbound_guard, "_RESOLVERS", executor)
        monkeypatch.setattr(
            outbound_guard, "_RESOLVER_SLOTS", threading.BoundedSemaphore(1)
        )
        with pytest.raises(TimeoutError):
            safe_fetch(
                "https://public.example.test/cat.png",
                timeout=10.0,
                total_timeout=1.0,
            )

    guarded_network.open_pool.assert_not_called()


def test_open_pinned_pool_http_and_https_transport_settings(monkeypatch, tmp_path):
    ca_file = str(tmp_path / "ca.pem")
    monkeypatch.setenv("SSL_CERT_FILE", ca_file)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv("http_proxy", "http://proxy.example.test:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.example.test:3128")

    http_pool = outbound_guard._open_pinned_pool(
        "http", PUBLIC_IP, "public.example.test", 80, 7.5
    )
    try:
        assert type(http_pool) is urllib3.HTTPConnectionPool
        assert http_pool.host == PUBLIC_IP
        assert http_pool.port == 80
        assert http_pool.retries is False
        assert http_pool.proxy is None
        assert http_pool.timeout.connect_timeout == 7.5
        assert http_pool.timeout.read_timeout == 7.5
    finally:
        http_pool.close()

    https_pool = outbound_guard._open_pinned_pool(
        "https", PUBLIC_IP, "public.example.test.", 443, 7.5
    )
    try:
        assert type(https_pool) is urllib3.HTTPSConnectionPool
        assert https_pool.host == PUBLIC_IP
        assert https_pool.port == 443
        assert https_pool.assert_hostname == "public.example.test"
        assert https_pool.conn_kw["server_hostname"] == "public.example.test"
        assert https_pool.cert_reqs == "CERT_REQUIRED"
        assert https_pool.retries is False
        assert https_pool.proxy is None
        assert https_pool.ca_certs == ca_file
        assert https_pool.ca_cert_dir is None
    finally:
        https_pool.close()


@pytest.mark.parametrize(
    ("scheme", "port", "pool_cls", "conn_cls"),
    [
        (
            "http",
            80,
            urllib3.HTTPConnectionPool,
            outbound_guard._DeadlineHTTPConnection,
        ),
        (
            "https",
            443,
            urllib3.HTTPSConnectionPool,
            outbound_guard._DeadlineHTTPSConnection,
        ),
    ],
)
def test_safe_fetch_uses_real_pinned_pool_and_safe_request_arguments(
    monkeypatch, scheme, port, pool_cls, conn_cls
):
    for name in ("S3_ENDPOINT", "S3_ENDPOINT_URL", "S3_SECURE", "STORAGE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MINIO_URL", "https://files.example.test")
    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", _synthetic_getaddrinfo)

    def forbid_unpinned(*args, **kwargs):
        raise AssertionError("Plain unpinned HTTP transport must not be called")

    monkeypatch.setattr(requests.Session, "request", forbid_unpinned)
    monkeypatch.setattr(
        urllib3.connectionpool.HTTPConnectionPool, "urlopen", forbid_unpinned
    )

    upstream = _fake_upstream(200, PNG_BYTES, {"Content-Type": "image/png"})
    with patch.object(
        pool_cls, "request", autospec=True, return_value=upstream
    ) as send:
        response = safe_fetch(
            f"{scheme}://public.example.test/cat.png",
            headers={"Accept-Encoding": "gzip"},
        )

    assert response.status_code == 200
    assert response.content == PNG_BYTES
    send.assert_called_once()

    pool = send.call_args.args[0]
    assert type(pool) is pool_cls
    assert pool.host == PUBLIC_IP
    assert pool.port == port
    assert pool.retries is False
    assert pool.proxy is None
    assert pool.ConnectionCls is conn_cls
    assert isinstance(pool.conn_kw.get("deadline"), float)
    if scheme == "https":
        assert pool.assert_hostname == "public.example.test"
        assert pool.conn_kw["server_hostname"] == "public.example.test"
        assert pool.cert_reqs == "CERT_REQUIRED"

    assert send.call_args.args[1:3] == ("GET", "/cat.png")
    assert send.call_args.kwargs["redirect"] is False
    assert send.call_args.kwargs["preload_content"] is False
    assert send.call_args.kwargs["headers"]["Host"] == "public.example.test"
    assert send.call_args.kwargs["headers"]["Accept-Encoding"] == "identity"
    upstream.stream.assert_called_once_with(64 * 1024, decode_content=False)


def test_refusal_messages_are_uniform_and_details_are_logged(guarded_network):
    with patch.object(outbound_guard.logger, "warning") as warn_log:
        messages: list[str] = []
        cases = [
            ("http://10.0.0.5/private.png", {}),
            ("https://files.example.test/bucket/secret.bin", {}),
            ("https://missing.example.invalid/a.png", {}),
            ("http://metadata.google.internal/computeMetadata/v1/", {}),
            ("https://public.example.test:8443/a.png", {"allowed_ports": {443}}),
        ]
        for url, kwargs in cases:
            with pytest.raises(SsrfBlocked) as exc_info:
                safe_fetch(url, **kwargs)
            messages.append(str(exc_info.value))

        guarded_network.open_pool.return_value.request.return_value = _fake_upstream(
            200, PNG_BYTES, {"Content-Encoding": "gzip"}
        )
        with pytest.raises(SsrfBlocked) as enc_exc:
            safe_fetch("https://public.example.test/encoded.png")
        messages.append(str(enc_exc.value))

    assert set(messages) == {outbound_guard._BLOCKED_URL_MESSAGE}
    logged_reasons = {call.kwargs.get("reason") for call in warn_log.call_args_list}
    assert {
        "private_or_internal_ip",
        "refused_address",
        "host_not_resolved",
        "metadata_hostname",
        "disallowed_port",
        "disallowed_content_encoding",
    } <= logged_reasons

    guarded_network.open_pool.return_value.request.side_effect = (
        urllib3.exceptions.HTTPError("internal socket detail 10.0.0.9")
    )
    with (
        patch.object(outbound_guard.logger, "warning") as transport_log,
        pytest.raises(FetchError) as fetch_exc,
    ):
        safe_fetch("https://public.example.test/err.png")
    assert str(fetch_exc.value) == outbound_guard._FETCH_FAILED_MESSAGE
    assert "10.0.0.9" not in str(fetch_exc.value)
    assert transport_log.call_args.kwargs["error"] == "internal socket detail 10.0.0.9"

    image_model = ImageEmbeddingModel.__new__(ImageEmbeddingModel)
    with pytest.raises(ValueError) as image_exc:
        image_model.preprocess("https://public.example.test/err.png")
    assert str(image_exc.value) == "Failed to fetch image from URL."
    assert "10.0.0.9" not in str(image_exc.value)


def test_allowed_ports_enforced_on_initial_and_redirect_hops(guarded_network):
    response = safe_fetch("https://public.example.test/cat.png", allowed_ports={443})
    assert response.status_code == 200
    assert guarded_network.open_pool.call_count == 1

    guarded_network.open_pool.reset_mock()
    with pytest.raises(SsrfBlocked):
        safe_fetch("https://public.example.test:8443/cat.png", allowed_ports={443})
    guarded_network.open_pool.assert_not_called()

    guarded_network.open_pool.return_value.request.return_value = _fake_upstream(
        302, headers={"Location": "https://public.example.test:8443/cat.png"}
    )
    with pytest.raises(SsrfBlocked):
        safe_fetch("https://public.example.test/start.png", allowed_ports={443})
    assert guarded_network.open_pool.call_count == 1


def test_ip_classification_matches_shared_address_classes():
    repo_root = Path(__file__).resolve().parents[3]
    gateway_netguard = repo_root / "agentcc-gateway" / "internal" / "netguard"
    shared = gateway_netguard / "testdata" / "address_classes.json"
    if not shared.is_file():
        if (repo_root / ".git").exists():
            pytest.fail(f"Expected shared address_classes.json at {shared}")
        pytest.skip("shared address_classes.json not present in standalone layout")
    cases = json.loads(shared.read_text(encoding="utf-8"))
    assert cases
    expected_map = {
        "public": IPClass.PUBLIC,
        "private": IPClass.PRIVATE,
        "never": IPClass.NEVER,
    }
    for case in cases:
        assert classify_ip(case["address"]) is expected_map[case["class"]]


def test_ip_classification_matches_backend_ssrf_guard():
    repo_root = Path(__file__).resolve().parents[3]
    futureagi_root = Path(__file__).resolve().parents[2]
    backend_guard_path = futureagi_root / "tfc" / "utils" / "ssrf_guard.py"
    if not backend_guard_path.is_file():
        if (repo_root / ".git").exists():
            pytest.fail(f"Expected backend ssrf_guard.py at {backend_guard_path}")
        pytest.skip("backend tfc/utils/ssrf_guard.py not present in standalone layout")
    spec = importlib.util.spec_from_file_location(
        "_backend_ssrf_guard_parity", backend_guard_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ModuleNotFoundError as exc:
        pytest.skip(f"backend dependency not present in standalone layout: {exc}")

    sample_addresses = [
        "8.8.8.8",
        "2606:4700:4700::1111",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "127.0.0.1",
        "::1",
        "169.254.169.254",
        "100.100.100.200",
        "168.63.129.16",
        "fd00:ec2::254",
        "fd00:c1::a9fe:a9fe",
        "fd20:ce::254",
        "fec0::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "::ffff:8.8.8.8",
        "64:ff9b::7f00:1",
        "64:ff9b::a00:5",
        "64:ff9b::808:808",
        "64:ff9b:1::a00:5",
        "::7f00:1",
        "::808:808",
        "::ffff:0:808:808",
        "2002:7f00:1::",
        "2002:808:808::",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    ]
    for address in sample_addresses:
        assert classify_ip(address).value == module.classify_ip(address).value
