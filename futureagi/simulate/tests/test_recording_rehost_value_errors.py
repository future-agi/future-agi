"""Regression tests for audio format aliases and non-rehostable recording payloads."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest
from structlog.testing import capture_logs

from simulate.temporal.utils import async_storage as storage
from tfc.utils.ssrf_guard import BodyTooLarge

URL = "https://recordings.invalid/audio?signature=synthetic-private"


@pytest.mark.parametrize(
    ("detected_format", "expected_extension"),
    [
        ("mov", "m4a"),
        ("matroska", "webm"),
        ("asf", "wma"),
        ("mov,mp4,m4a,3gp,3g2,mj2", "m4a"),
        ("matroska,webm", "webm"),
    ],
)
def test_detected_audio_extension_accepts_ffmpeg_container_aliases(
    detected_format: str,
    expected_extension: str,
):
    with patch(
        "tfc.utils.storage.detect_audio_format",
        return_value=detected_format,
    ):
        assert storage._detected_audio_extension(b"audio") == expected_extension


def test_sync_rehost_succeeds_for_mov_container_alias():
    response = httpx.Response(
        200,
        content=b"fake-m4a",
        request=httpx.Request("GET", URL),
    )
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(storage, "safe_fetch", return_value=response),
        patch("tfc.utils.storage.detect_audio_format", return_value="mov"),
        patch(
            "tfc.utils.storage.upload_audio_to_s3",
            return_value="https://storage.invalid/call-recordings/p/retell/c/audio.m4a",
        ) as upload,
        capture_logs() as logs,
    ):
        url, size = storage.convert_audio_url_to_s3_sync(
            "c",
            URL,
            provider="retell",
            project_id="p",
        )

    assert url.endswith(".m4a")
    assert size == len(b"fake-m4a")
    assert upload.call_args.kwargs["object_key"].endswith("/audio.m4a")
    assert not [entry for entry in logs if entry.get("log_level") == "error"]


def test_sync_rehost_skips_empty_body_at_warning_level():
    response = httpx.Response(200, content=b"", request=httpx.Request("GET", URL))
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(storage, "safe_fetch", return_value=response),
        patch("tfc.utils.storage.detect_audio_format") as detect,
        capture_logs() as logs,
    ):
        assert storage.convert_audio_url_to_s3_sync("c", URL, provider="retell") == (
            URL,
            0,
        )

    detect.assert_not_called()
    assert logs == [
        {
            "event": "recording_rehost_skipped",
            "log_level": "warning",
            "reason": "empty_body",
            "artifact_type": "audio",
            "provider": "retell",
        }
    ]


def test_sync_rehost_skips_unsupported_format_at_warning_level():
    response = httpx.Response(
        200,
        content=b"<html>err</html>",
        request=httpx.Request("GET", URL),
    )
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(storage, "safe_fetch", return_value=response),
        patch("tfc.utils.storage.detect_audio_format", return_value="tty"),
        capture_logs() as logs,
    ):
        assert storage.convert_audio_url_to_s3_sync("c", URL, provider="retell") == (
            URL,
            0,
        )

    assert logs == [
        {
            "event": "recording_rehost_skipped",
            "log_level": "warning",
            "reason": "unsupported_format",
            "artifact_type": "audio",
            "provider": "retell",
        }
    ]


def test_sync_rehost_skips_oversized_body_at_warning_level():
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(storage, "safe_fetch", side_effect=BodyTooLarge("too big")),
        capture_logs() as logs,
    ):
        assert storage.convert_audio_url_to_s3_sync("c", URL, provider="retell") == (
            URL,
            0,
        )

    assert logs == [
        {
            "event": "recording_rehost_skipped",
            "log_level": "warning",
            "reason": "too_large",
            "artifact_type": "audio",
            "provider": "retell",
        }
    ]


def test_sync_rehost_ignores_whitespace_only_audio_url():
    with (
        patch.object(storage, "safe_fetch") as fetch,
        capture_logs() as logs,
    ):
        assert storage.convert_audio_url_to_s3_sync("c", "   ", provider="retell") == (
            "   ",
            0,
        )

    fetch.assert_not_called()
    assert logs == []


async def test_async_rehost_skips_empty_body_at_warning_level():
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch("tfc.utils.ssrf_guard.assert_url_host_public"),
        patch.object(storage, "download_audio_from_url_async", return_value=b""),
        capture_logs() as logs,
    ):
        assert await storage.convert_audio_url_to_s3_async_with_size(
            "c",
            URL,
            provider="retell",
        ) == (URL, 0)

    assert logs == [
        {
            "event": "recording_rehost_skipped",
            "log_level": "warning",
            "reason": "empty_body",
            "artifact_type": "audio",
            "provider": "retell",
        }
    ]
