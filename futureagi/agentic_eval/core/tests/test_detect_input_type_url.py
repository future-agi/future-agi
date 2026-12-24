"""``detect_input_type`` only needs the leading bytes of a URL target to sniff
its media type. It must not pull the whole object: eval workers call it for
every entry, and a full download of a multi-megabyte recording per eval is
what turned an S3 bucket into a $65/day egress bill.

The sniff goes through the URL guard (``safe_fetch``), so a URL on a private,
loopback, link-local or metadata address, or on a storage endpoint's address,
is never fetched and raises ``MediaNotAccessibleError``."""

import socket
from unittest.mock import Mock, patch

import pytest
import urllib3

from agentic_eval.core.utils import functions as functions_module
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from tfc.utils import ssrf_guard, storage_client
from tfc.utils.ssrf_guard import SsrfResponse

WAV_HEADER = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24
PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64
PDF_HEADER = b"%PDF-1.7\n"


def _response(status, body=b"", content_type="application/octet-stream"):
    return SsrfResponse(status, {"Content-Type": content_type}, body, "unused")


@pytest.mark.unit
def test_url_sniff_asks_only_for_the_leading_bytes(monkeypatch):
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append((url, kwargs))
        return _response(206, WAV_HEADER, "audio/wav")

    monkeypatch.setattr(functions_module, "safe_fetch", fake_fetch)

    result = functions_module.detect_input_type("https://bucket.example/rec.wav")

    assert result == {"type": "audio"}
    ((url, kwargs),) = calls
    assert url == "https://bucket.example/rec.wav"
    assert kwargs["method"] == "GET"
    # The budget caps the read whatever the server sends.
    assert kwargs["max_bytes"] == functions_module._URL_SNIFF_BYTES
    assert kwargs["truncate_at_max_bytes"] is True
    assert kwargs["headers"] == {
        "Range": f"bytes=0-{functions_module._URL_SNIFF_BYTES - 1}"
    }
    assert kwargs["refuse_address"] is storage_client.storage_endpoint_address
    # One link holds the check for at most 30 seconds, whatever the server does.
    assert (kwargs["timeout"], kwargs["total_timeout"]) == (30, 30)


@pytest.mark.unit
def test_url_sniff_gives_up_on_a_slow_server_after_30_seconds(monkeypatch):
    # An image sent one byte every 10 seconds: no single read is slow enough to
    # time out, so only the overall limit ends it. The link then counts as text.
    now = [0.0]
    monkeypatch.setattr(ssrf_guard, "_monotonic", lambda: now[0])

    def stream(amount):
        for byte in PNG_HEADER:
            now[0] += 10
            yield bytes([byte])

    response = Mock(status=200, headers=urllib3.HTTPHeaderDict(), stream=stream)
    address = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]
    with (
        patch.object(ssrf_guard.socket, "getaddrinfo", return_value=address),
        patch.object(ssrf_guard, "_open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.return_value = response
        result = functions_module.detect_input_type("https://slow.example/pic")

    assert result == {"type": "text"}
    assert now[0] == 30


@pytest.mark.unit
def test_url_sniff_reads_the_magic_header_of_a_full_answer(monkeypatch):
    # A server that answers 200 with a body inside the budget: the type comes
    # from the magic bytes even when Content-Type is generic.
    monkeypatch.setattr(
        functions_module, "safe_fetch", lambda url, **kwargs: _response(200, PNG_HEADER)
    )

    assert functions_module.detect_input_type("https://bucket.example/x") == {
        "type": "image"
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "headers",
    [{}, {"Content-Type": "application/octet-stream"}],
    ids=["no-type", "generic-type"],
)
@pytest.mark.parametrize(
    ("header", "media_type"),
    [(WAV_HEADER, "audio"), (PNG_HEADER, "image"), (PDF_HEADER, "pdf")],
    ids=["wav", "png", "pdf"],
)
def test_url_sniff_reads_a_server_that_ignores_the_range_and_answers_only_get(
    header, media_type, headers
):
    # A customer's own endpoint: the whole file with status 200, no media type,
    # and 405 for HEAD. The real guard cuts the body, so one GET is enough.
    chunks_read = []

    def request(method, path, **kwargs):
        response = Mock()
        response.status = 200 if method == "GET" else 405
        response.headers = urllib3.HTTPHeaderDict(headers)

        def stream(amount):
            for chunk in (header.ljust(amount, b"\x00"), b"\x00" * amount):
                chunks_read.append(len(chunk))
                yield chunk

        response.stream = stream
        return response

    address = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]
    with (
        patch.object(ssrf_guard.socket, "getaddrinfo", return_value=address),
        patch.object(ssrf_guard, "_open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.side_effect = request
        result = functions_module.detect_input_type("https://api.example/files/7")

    assert result == {"type": media_type}
    assert [call.args[0] for call in open_pool.return_value.request.mock_calls] == [
        "GET"
    ]
    assert len(chunks_read) == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.7/recording.wav",
        "http://127.0.0.1:8000/internal/status",
        "http://[::1]/recording.wav",
    ],
)
def test_url_sniff_turns_away_a_private_or_metadata_address(url):
    # The real guard refuses these IP literals before any connection is made
    # and raises MediaNotAccessibleError.
    with patch.object(
        ssrf_guard,
        "_open_pinned_pool",
        side_effect=AssertionError("a connection was opened"),
    ):
        with pytest.raises(MediaNotAccessibleError):
            functions_module.detect_input_type(url)
