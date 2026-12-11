"""Outbound address checks and storage-address refusal in model serving.

All hostnames, IP addresses, and payloads are synthetic; no network I/O or
model weight downloads occur.
"""

import importlib.util
import io
import ipaddress
import json
import socket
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
    response.stream.side_effect = lambda _size=65536: iter([body] if body else [])
    return response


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
    assert req_headers["Host"] == "public.example.test"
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

    with pytest.raises(SsrfBlocked, match="refused address"):
        safe_fetch("http://alias.example.test:9000/bucket/obj")
    with pytest.raises(SsrfBlocked, match="refused address"):
        safe_fetch("https://alias.example.test:9000/bucket/obj")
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
    with pytest.raises(FetchError):
        safe_fetch("https://public.example.test/fail.bin")


def test_ip_classification_matches_shared_address_classes():
    repo_root = Path(__file__).resolve().parents[3]
    gateway_netguard = repo_root / "agentcc-gateway" / "internal" / "netguard"
    shared = gateway_netguard / "testdata" / "address_classes.json"
    if not shared.is_file():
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
    futureagi_root = Path(__file__).resolve().parents[2]
    backend_guard_path = futureagi_root / "tfc" / "utils" / "ssrf_guard.py"
    if not backend_guard_path.is_file():
        pytest.skip("backend tfc/utils/ssrf_guard.py not present in standalone layout")
    spec = importlib.util.spec_from_file_location(
        "_backend_ssrf_guard_parity", backend_guard_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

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
