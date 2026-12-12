"""Security tests for llm_payloads local-file blocking (C1202) and SSRF redirect blocking (OME-1799)."""

from __future__ import annotations

import base64
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.utils.llm_payloads import (
    _coerce_pdf_bytes,
    build_file_reference_content,
    build_media_content_block,
    build_pdf_content,
    normalize_to_bytes,
    standardize_to_data_uri,
)
from agentic_eval.core.utils.model_config import LiteLlmProvider
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError


@pytest.mark.unit
def test_local_filesystem_reads_are_blocked_in_llm_payloads(tmp_path):
    """P0 C1202: local paths must never be read from disk or inlined as base64."""
    secret_file = tmp_path / "secret.txt"
    secret_file.write_bytes(b"TOP_SECRET_CREDENTIAL_DO_NOT_EXFILTRATE")
    secret_path = str(secret_file)
    secret_b64 = base64.b64encode(b"TOP_SECRET_CREDENTIAL_DO_NOT_EXFILTRATE").decode()

    # 1) normalize_to_bytes refuses local file paths
    assert normalize_to_bytes(secret_path) is None
    assert normalize_to_bytes(f"file://{secret_path}") is None

    # 2) standardize_to_data_uri refuses local paths and file:// URIs
    for bad in (secret_path, "./secret.txt", "../secret.txt", f"file://{secret_path}"):
        with pytest.raises(MediaNotAccessibleError):
            standardize_to_data_uri(bad, "application/pdf")

    # 3) _coerce_pdf_bytes refuses local file paths instead of open(s, "rb")
    with pytest.raises(MediaNotAccessibleError):
        _coerce_pdf_bytes(secret_path)
    with pytest.raises(ValueError, match="local filesystem paths are not allowed"):
        _coerce_pdf_bytes("not_valid_base64_at_all!!!")

    # Valid raw bytes and base64 continue to work
    valid_bytes = b"%PDF-1.4 sample"
    assert normalize_to_bytes(valid_bytes) == valid_bytes
    assert _coerce_pdf_bytes(base64.b64encode(valid_bytes).decode()) == valid_bytes
    uri = standardize_to_data_uri(valid_bytes, "application/pdf")
    assert uri.startswith("data:application/pdf;base64,")
    assert secret_b64 not in uri


def _fake_getaddrinfo(host, port, *args, **kwargs):
    ip = "127.0.0.1" if host in ("127.0.0.1", "localhost") else "93.184.216.34"
    return [(2, 1, 6, "", (ip, port or 80))]


def _mock_redirect_to_loopback_pool(*args, **kwargs):
    """Return a fake urllib3 pool whose first request returns 302 -> http://127.0.0.1/secret."""
    redirect_resp = MagicMock()
    redirect_resp.status = 302
    redirect_resp.headers = {"Location": "http://127.0.0.1/secret-media"}
    redirect_resp.release_conn = MagicMock()
    redirect_resp.drain_conn = MagicMock()

    pool = MagicMock()
    pool.urlopen.return_value = redirect_resp
    pool.close = MagicMock()
    return pool


@pytest.mark.unit
def test_ssrf_302_redirect_to_loopback_blocked_for_eval_media_image():
    """Eval-media image fetch following 302 -> http://127.0.0.1 must raise MediaNotAccessibleError."""
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_fake_getaddrinfo),
        patch(
            "tfc.utils.ssrf_guard._open_pinned_pool",
            side_effect=_mock_redirect_to_loopback_pool,
        ),
    ):
        with pytest.raises(MediaNotAccessibleError):
            build_media_content_block(
                "https://public-media.example.com/redirect.png",
                "image",
                "image_input",
            )


@pytest.mark.unit
def test_ssrf_302_redirect_to_loopback_blocked_for_bedrock_pdf_and_file_ref():
    """Bedrock PDF and file-reference fetchers must go through safe_fetch and block
    both direct loopback/metadata URLs and 302 -> 127.0.0.1 redirects."""
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_fake_getaddrinfo),
        patch(
            "tfc.utils.ssrf_guard._open_pinned_pool",
            side_effect=_mock_redirect_to_loopback_pool,
        ),
    ):
        with pytest.raises(MediaNotAccessibleError):
            build_pdf_content(
                provider=LiteLlmProvider.AWS_BEDROCK_ANTHROPIC,
                file_id="https://public-media.example.com/redirect.pdf",
            )
        with pytest.raises(MediaNotAccessibleError):
            build_file_reference_content(
                provider=LiteLlmProvider.AWS_BEDROCK_ANTHROPIC,
                file_id="https://public-media.example.com/redirect.pdf",
                mime_type="application/pdf",
            )

    # Direct cloud metadata IP must also be rejected immediately
    with pytest.raises(MediaNotAccessibleError):
        build_pdf_content(
            provider=LiteLlmProvider.AWS_BEDROCK_ANTHROPIC,
            file_id="http://169.254.169.254/latest/meta-data/",
        )


@pytest.mark.unit
def test_detect_and_build_media_blocks_does_not_swallow_media_not_accessible():
    """Stage-2 untyped URL detection must propagate MediaNotAccessibleError."""
    from agentic_eval.core.utils.llm_payloads import detect_and_build_media_blocks

    with patch(
        "agentic_eval.core.utils.functions.detect_input_type",
        side_effect=MediaNotAccessibleError(key="input"),
    ):
        with pytest.raises(MediaNotAccessibleError):
            detect_and_build_media_blocks(
                inputs={"input": "http://169.254.169.254/latest/meta-data/"},
                required_keys=["input"],
                input_data_types={},
            )


@pytest.mark.unit
@pytest.mark.parametrize(
    "uri",
    [
        "gs://private-bucket/secret.png",
        "GS://private-bucket/secret.pdf",
        "s3://internal-bucket/secret.mp3",
        "S3://internal-bucket/secret.pdf",
    ],
)
def test_cloud_storage_uris_gs_and_s3_are_rejected_in_llm_payloads(uri):
    """gs:// and s3:// URIs must never pass through standardize_to_data_uri or media blocks."""
    from agentic_eval.core.utils.llm_payloads import is_url_like

    assert is_url_like(uri) is False
    with pytest.raises(MediaNotAccessibleError):
        standardize_to_data_uri(uri, "application/pdf")
    for media_type in ("image", "audio", "pdf"):
        with pytest.raises(MediaNotAccessibleError):
            build_media_content_block(uri, media_type, "media_input")
