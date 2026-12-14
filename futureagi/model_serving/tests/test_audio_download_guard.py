"""Tests for metadata-host guard and redacted retry logs in audio downloads."""

import socket
from unittest.mock import Mock, patch

import pytest
import urllib3
from app.utils import outbound_guard, utils
from structlog.testing import capture_logs

# The guard refuses configured storage endpoints, so each test names one it
# resolves to an address of its own.
STORAGE_HOST = "files.example.test"
STORAGE_IP = "93.184.216.40"
CDN_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _storage_endpoint(monkeypatch):
    for name in ("S3_ENDPOINT", "S3_ENDPOINT_URL", "S3_SECURE", "STORAGE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MINIO_URL", f"https://{STORAGE_HOST}")


@pytest.mark.parametrize(
    ("url", "refused_by_name"),
    [
        ("http://metadata.google.internal/computeMetadata/v1/token", True),
        ("http://metadata.google.internal./computeMetadata/v1/token", True),
        ("http://metadata.goog/computeMetadata/v1/", True),
        ("http://metadata/latest/meta-data/", True),
        ("http://instance-data.ec2.internal/latest/meta-data/", True),
        # localhost names are refused by name, before any DNS lookup.
        ("http://localhost/local.mp3", True),
        ("http://LOCALHOST./local.mp3", True),
        ("http://api.localhost:8000/local.mp3", True),
        ("http://169.254.169.254/latest/meta-data/?token=meta_secret", False),
        ("http://[fd00:ec2::254]/latest/meta-data/", False),
        ("http://10.0.0.5/private.mp3", False),
        ("http://127.0.0.1/local.mp3", False),
        ("http://100.64.0.1/cgnat.mp3", False),
    ],
)
def test_download_audio_from_url_blocks_metadata_and_private_targets(
    url, refused_by_name
):
    def _forbid_dns(host, *args, **kwargs):
        if host == STORAGE_HOST:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (STORAGE_IP, 0))]
        if refused_by_name:
            raise AssertionError(
                f"DNS lookup attempted for a host refused by name {host!r}"
            )
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host.strip("[]"), 0))]

    with (
        patch.object(outbound_guard.socket, "getaddrinfo", side_effect=_forbid_dns),
        patch.object(utils.urllib3, "HTTPConnectionPool") as http_pool,
        patch.object(utils.urllib3, "HTTPSConnectionPool") as https_pool,
        patch.object(utils.time, "sleep") as mock_sleep,
        capture_logs() as logs,
    ):
        with pytest.raises(utils.AudioFetchBlockedError, match="not allowed"):
            utils.download_audio_from_url(url, max_retries=3)

    http_pool.assert_not_called()
    https_pool.assert_not_called()
    mock_sleep.assert_not_called()
    assert url not in str(logs)
    assert "meta_secret" not in str(logs)


def test_download_audio_from_url_blocks_redirect_to_metadata_host():
    redirect_resp = Mock()
    redirect_resp.status = 302
    redirect_resp.headers = urllib3.HTTPHeaderDict(
        {"Location": "http://metadata.google.internal/computeMetadata/v1/"}
    )
    redirect_resp.stream.return_value = iter([])

    def _resolve(host, *args, **kwargs):
        if host == "cdn.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (CDN_IP, 0))]
        if host == STORAGE_HOST:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (STORAGE_IP, 0))]
        raise AssertionError(f"Unexpected DNS lookup for {host!r}")

    with (
        patch.object(outbound_guard.socket, "getaddrinfo", side_effect=_resolve),
        patch.object(outbound_guard, "_open_pinned_pool") as open_pool,
        patch.object(utils.time, "sleep") as mock_sleep,
    ):
        open_pool.return_value.request.return_value = redirect_resp
        with pytest.raises(utils.AudioFetchBlockedError, match="not allowed"):
            utils.download_audio_from_url(
                "https://cdn.example.test/start.mp3",
                max_retries=3,
            )

    open_pool.assert_called_once()
    mock_sleep.assert_not_called()


def test_download_audio_from_url_redacts_malformed_and_retry_errors():
    malformed = "https://cdn.example.test:port_secret_99/audio.mp3?sig=sig_secret_99"
    with (
        patch.object(utils.time, "sleep") as mock_sleep,
        capture_logs() as logs,
    ):
        with pytest.raises(ValueError) as exc_info:
            utils.download_audio_from_url(malformed, max_retries=3)

    mock_sleep.assert_not_called()
    assert "port_secret_99" not in str(exc_info.value)
    assert "sig_secret_99" not in str(exc_info.value)
    assert "port_secret_99" not in str(logs)
    assert "sig_secret_99" not in str(logs)

    signed = "https://cdn.example.test/priv-dir/clip.mp3?X-Amz-Signature=retry_sig_88"
    err = urllib3.exceptions.HTTPError(
        "HTTPSConnectionPool(host='cdn.example.test', port=443): "
        "Max retries exceeded with url: /priv-dir/clip.mp3?X-Amz-Signature=retry_sig_88"
    )

    def _resolve_public(host, *args, **kwargs):
        ip = STORAGE_IP if host == STORAGE_HOST else CDN_IP
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    with (
        patch.object(outbound_guard.socket, "getaddrinfo", side_effect=_resolve_public),
        patch.object(outbound_guard, "_open_pinned_pool") as open_pool,
        patch.object(utils.time, "sleep"),
        capture_logs() as retry_logs,
    ):
        open_pool.return_value.request.side_effect = err
        with pytest.raises(ValueError, match="Max retries exceeded"):
            utils.download_audio_from_url(signed, max_retries=2)

    assert any(ev.get("event") == "audio_download_attempt_failed" for ev in retry_logs)
    rendered = str(retry_logs)
    assert signed not in rendered
    assert "retry_sig_88" not in rendered
    assert "priv-dir" not in rendered
