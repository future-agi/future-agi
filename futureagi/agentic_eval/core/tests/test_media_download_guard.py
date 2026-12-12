"""The media a model call reads (an image or audio URL from an eval input) is
fetched through the URL guard, the same way its type was sniffed. A server
that answers the first request with a redirect to a private, loopback or
metadata address gets no second request, and such an address is never asked
directly. Hosts, addresses and bytes are synthetic; nothing leaves the
process."""

import base64
import ipaddress
import socket
from collections.abc import Iterator
from unittest.mock import MagicMock, Mock, patch

import pytest
import urllib3

from agentic_eval.core.utils import functions
from tfc.utils.ssrf_guard import SsrfBlocked

ADDRESSES: dict[str, str] = {
    "media.example.test": "8.8.8.8",
    # The configured storage endpoint (MINIO_URL below).
    "files.example.test": "93.184.216.34",
}
PRIVATE_TARGETS: list[str] = [
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.7/internal/picture.jpg",
    "http://127.0.0.1:8000/internal/status",
]
HELPERS = [functions.download_image_to_base64, functions.download_audio_to_base64]


def _answer(host: str, *args, **kwargs) -> list[tuple]:
    """getaddrinfo for the hosts above and for IP literals; nothing else
    resolves."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if host not in ADDRESSES:
            raise socket.gaierror("synthetic: unknown host") from None
        address = ipaddress.ip_address(ADDRESSES[host])
    if address.version == 6:
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (str(address), 0, 0, 0))]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (str(address), 0))]


def _upstream(status: int, body: bytes = b"", headers: dict | None = None) -> Mock:
    """A urllib3-like response from the pinned connection pool."""
    response: Mock = Mock()
    response.status = status
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


@pytest.fixture
def open_pool(monkeypatch) -> Iterator[MagicMock]:
    """Every lookup is answered by _answer; every connection goes to a fake
    pool the test programs."""
    for name in ("S3_ENDPOINT", "S3_ENDPOINT_URL", "S3_SECURE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MINIO_URL", "https://files.example.test")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "https://files.example.test")
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_answer),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as pool,
    ):
        yield pool


@pytest.mark.parametrize("helper", HELPERS)
@pytest.mark.parametrize("target", PRIVATE_TARGETS)
def test_a_redirect_to_a_private_or_metadata_address_gets_no_second_request(
    open_pool, helper, target
):
    open_pool.return_value.request.return_value = _upstream(
        302, headers={"Location": target}
    )

    with pytest.raises(SsrfBlocked):
        helper("https://media.example.test/media/clip")

    # Only the first, public hop was connected to.
    open_pool.assert_called_once()


@pytest.mark.parametrize("helper", HELPERS)
@pytest.mark.parametrize("url", PRIVATE_TARGETS + ["https://files.example.test/b/x"])
def test_a_private_metadata_or_storage_url_is_not_asked_at_all(open_pool, helper, url):
    with pytest.raises(SsrfBlocked):
        helper(url)

    open_pool.assert_not_called()


def test_a_public_image_is_read_through_the_guard(open_pool):
    open_pool.return_value.request.return_value = _upstream(
        200, b"synthetic-jpeg", {"Content-Type": "image/jpeg"}
    )

    encoded = functions.download_image_to_base64("https://media.example.test/a.jpg")

    assert encoded == base64.b64encode(b"synthetic-jpeg").decode("utf-8")
    open_pool.assert_called_once()


def test_a_public_audio_file_is_read_through_the_guard(open_pool):
    open_pool.return_value.request.return_value = _upstream(
        200, b"synthetic-audio", {"Content-Type": "audio/mpeg"}
    )

    encoded = functions.download_audio_to_base64("https://media.example.test/a.mp3")

    assert encoded == base64.b64encode(b"synthetic-audio").decode("utf-8")
    open_pool.assert_called_once()
