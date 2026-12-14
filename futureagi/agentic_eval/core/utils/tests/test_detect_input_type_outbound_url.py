"""Outbound URL host validation tests for detect_input_type."""

from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.utils.functions import detect_input_type


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1/image.png",
        "http://localhost:8080/image.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://10.0.0.1/internal.png",
        "http://[::1]/image.png",
        "file:///etc/passwd",
        "https://user:secret@example.com/image.png",
    ],
)
def test_detect_input_type_refuses_disallowed_urls_without_network(blocked_url):
    with (
        patch("tfc.utils.ssrf_httpx.pinned_client") as mock_client,
        patch("agentic_eval.core.utils.functions.requests.get") as mock_requests_get,
    ):
        result = detect_input_type(blocked_url)
    assert result == {"type": "text"}
    mock_client.assert_not_called()
    mock_requests_get.assert_not_called()


def test_detect_input_type_sniffs_allowed_public_url():
    png_header = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 16
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"Content-Type": "image/png"}
    resp.iter_bytes.return_value = [png_header]
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False

    client = MagicMock()
    client.stream.return_value = resp
    client.__enter__.return_value = client
    client.__exit__.return_value = False

    with (
        patch("tfc.utils.ssrf_httpx.check_outbound_url") as mock_check,
        patch("tfc.utils.ssrf_httpx.pinned_client", return_value=client),
        patch("agentic_eval.core.utils.functions.requests.get") as mock_requests_get,
    ):
        result = detect_input_type("https://cdn.example.com/asset.bin")

    mock_check.assert_called_once_with(
        "https://cdn.example.com/asset.bin", allow_private=False
    )
    mock_requests_get.assert_not_called()
    assert result == {"type": "image"}
