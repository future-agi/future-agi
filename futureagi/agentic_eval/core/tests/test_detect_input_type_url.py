"""``detect_input_type`` only needs the leading bytes of a URL target to sniff
its media type, and must always route URL fetches through SSRF-guarded
``safe_fetch`` with a strict byte cap so internal/IMDS targets are blocked and
multi-megabyte objects are never pulled in full."""

import pytest

from agentic_eval.core.utils import functions as functions_module
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from tfc.utils.ssrf_guard import SsrfResponse


@pytest.mark.unit
def test_url_sniff_reads_only_leading_bytes(monkeypatch):
    calls = []

    def fake_safe_fetch(url, **kwargs):
        calls.append((url, kwargs))
        return SsrfResponse(
            200,
            {"Content-Type": "audio/wav"},
            b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24,
            url,
        )

    monkeypatch.setattr(functions_module, "safe_fetch", fake_safe_fetch)

    result = functions_module.detect_input_type("https://bucket.example/rec.wav")

    assert result == {"type": "audio"}
    assert len(calls) == 1
    _, kwargs = calls[0]
    assert kwargs.get("max_bytes") == functions_module._URL_SNIFF_BYTES
    assert kwargs.get("truncate_at_max_bytes") is True


@pytest.mark.unit
def test_url_sniff_identifies_png_magic_with_generic_content_type(monkeypatch):
    body = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 1000

    monkeypatch.setattr(
        functions_module,
        "safe_fetch",
        lambda url, **kwargs: SsrfResponse(
            200,
            {"Content-Type": "application/octet-stream"},
            body[: kwargs.get("max_bytes", len(body))],
            url,
        ),
    )

    assert functions_module.detect_input_type("https://bucket.example/x") == {
        "type": "image"
    }


@pytest.mark.unit
def test_url_sniff_blocks_private_and_imds_urls():
    # Real SSRF guard blocks metadata and loopback endpoints before any network I/O
    # and raises MediaNotAccessibleError instead of falling back to plain text.
    with pytest.raises(MediaNotAccessibleError):
        functions_module.detect_input_type("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(MediaNotAccessibleError):
        functions_module.detect_input_type("http://127.0.0.1:8080/secret.wav")
