"""Tests for graceful audio duration handling when the optional ``av`` extra
is absent in slim builds.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from ee.usage.utils import usage_entries
from tfc.utils.lazy_extras import _MissingExtra


def test_process_audio_skips_fetch_and_returns_zero_when_av_missing():
    missing_av = _MissingExtra("av", "audio")
    with (
        patch.object(usage_entries, "av", missing_av),
        patch.object(usage_entries, "_fetch_audio_url") as fetch_url,
        patch.object(usage_entries, "upload_audio_to_s3") as upload_s3,
        patch.object(usage_entries, "logger") as mock_logger,
    ):
        duration = usage_entries.process_audio("https://example.test/sample.wav")

    assert duration == 0.0
    fetch_url.assert_not_called()
    upload_s3.assert_not_called()
    mock_logger.warning.assert_called_once_with(
        "audio_duration_skipped_missing_extra",
        extras_group="audio",
        module="av",
    )
    mock_logger.exception.assert_not_called()


def test_check_audio_in_mappings_does_not_log_exception_when_av_missing():
    missing_av = _MissingExtra("av", "audio")
    config = {"mappings": {"audio_input": "https://example.test/sample.wav"}}
    with (
        patch.object(usage_entries, "av", missing_av),
        patch.object(
            usage_entries,
            "detect_input_type",
            return_value={"type": "audio"},
        ),
        patch.object(usage_entries, "_fetch_audio_url") as fetch_url,
        patch.object(usage_entries, "logger") as mock_logger,
    ):
        has_audio, total_duration = usage_entries.check_audio_in_mappings(config)

    assert has_audio is True
    assert total_duration == 0.0
    fetch_url.assert_not_called()
    mock_logger.exception.assert_not_called()
    mock_logger.warning.assert_called_once_with(
        "audio_duration_skipped_missing_extra",
        extras_group="audio",
        module="av",
    )


def test_process_audio_uses_av_when_available():
    container = MagicMock()
    container.__enter__.return_value.duration = 2_500_000
    fake_av = MagicMock()
    fake_av.open.return_value = container
    with patch.object(usage_entries, "av", fake_av):
        duration = usage_entries.process_audio(b"synthetic-audio")

    assert duration == 2.5
    fake_av.open.assert_called_once()
