"""``detect_input_type`` only needs the leading bytes of a URL target to sniff
its media type. It must not pull the whole object: eval workers call it for
every entry, and a full download of a multi-megabyte recording per eval is
what turned an S3 bucket into a $65/day egress bill.

The sniff goes through the URL guard (``safe_fetch``), so a URL on a private,
loopback, link-local or metadata address, or on a storage endpoint's address,
is never fetched and raises ``MediaNotAccessibleError``."""

from unittest.mock import patch

import pytest

from agentic_eval.core.utils import functions as functions_module
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from tfc.utils import ssrf_guard, storage_client
from tfc.utils.ssrf_guard import BodyTooLarge, SsrfResponse

WAV_HEADER = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24
PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64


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
    assert kwargs["headers"] == {
        "Range": f"bytes=0-{functions_module._URL_SNIFF_BYTES - 1}"
    }
    assert kwargs["refuse_address"] is storage_client.storage_endpoint_address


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
def test_url_sniff_asks_for_headers_when_the_range_is_ignored(monkeypatch):
    # A server that ignores the range and sends more than the budget is not
    # read further; the type comes from a HEAD request's Content-Type.
    methods = []

    def fake_fetch(url, **kwargs):
        methods.append(kwargs["method"])
        if kwargs["method"] == "GET":
            raise BodyTooLarge("URL body exceeds 8192 byte limit.")
        assert kwargs["refuse_address"] is storage_client.storage_endpoint_address
        return _response(200, b"", "image/png")

    monkeypatch.setattr(functions_module, "safe_fetch", fake_fetch)

    assert functions_module.detect_input_type("https://bucket.example/x") == {
        "type": "image"
    }
    assert methods == ["GET", "HEAD"]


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
