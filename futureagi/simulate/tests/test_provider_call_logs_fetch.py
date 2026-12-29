"""Unit tests for Vapi and Retell call-log fetching and error surfacing."""

from __future__ import annotations

import gzip
import json
from unittest.mock import patch

import pytest

from ee.voice.services.retell_service import RetellService
from tfc.utils.ssrf_guard import SsrfBlocked
from tracer.utils.vapi_recording import CallLogFetchError, VapiRecordingService


class _FakeResponse:
    def __init__(self, status_code: int, content: bytes):
        self.status_code = status_code
        self.content = content

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_retell_iter_call_logs_parses_plain_text_and_jsonl():
    body = (
        b'{"body": "call started", "severityText": "INFO", "level": 30}\n'
        b"2026-12-18 INFO agent greeted caller\n"
        b"2026-12-18 ERROR tool timeout\n"
    )
    service = RetellService(api_key="test-key")
    with (
        patch("tfc.utils.ssrf_httpx.refuse_internal_name"),
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=_FakeResponse(200, body),
        ) as mock_fetch,
    ):
        entries = list(
            service.iter_call_logs(
                "https://retell-logs.example.com/call-1.log",
                verify_ssl=True,
                call_id="call-1",
            )
        )

    mock_fetch.assert_called_once()
    assert len(entries) == 3
    assert entries[0]["body"] == "call started"
    assert entries[1]["severityText"] == "INFO"
    assert entries[1]["attributes"]["category"] == "retell"
    assert entries[2]["severityText"] == "ERROR"
    assert entries[2]["level"] == 50


def test_retell_iter_call_logs_handles_gzip_payload():
    payload = gzip.compress(b"WARN latency spike\n")
    service = RetellService(api_key="test-key")
    with (
        patch("tfc.utils.ssrf_httpx.refuse_internal_name"),
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=_FakeResponse(200, payload),
        ),
    ):
        entries = list(
            service.iter_call_logs(
                "https://retell-logs.example.com/call-2.log.gz",
                verify_ssl=True,
            )
        )
    assert len(entries) == 1
    assert entries[0]["severityText"] == "WARN"


def test_retell_iter_call_logs_surfaces_auth_provider_and_ssrf_errors():
    service = RetellService(api_key="bad-key")
    with (
        patch("tfc.utils.ssrf_httpx.refuse_internal_name"),
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=_FakeResponse(401, b"unauthorized"),
        ),
        pytest.raises(CallLogFetchError, match="credentials"),
    ):
        list(
            service.iter_call_logs(
                "https://retell-logs.example.com/call-3.log",
                verify_ssl=True,
            )
        )

    with (
        patch("tfc.utils.ssrf_httpx.refuse_internal_name"),
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=_FakeResponse(502, b"bad gateway"),
        ),
        pytest.raises(CallLogFetchError, match="HTTP 502"),
    ):
        list(
            service.iter_call_logs(
                "https://retell-logs.example.com/call-4.log",
                verify_ssl=True,
            )
        )

    with (
        patch(
            "tfc.utils.ssrf_httpx.refuse_internal_name",
            side_effect=SsrfBlocked("blocked"),
        ),
        pytest.raises(CallLogFetchError, match="network safety policy"),
    ):
        list(
            service.iter_call_logs(
                "https://169.254.169.254/latest",
                verify_ssl=True,
            )
        )


def test_vapi_iter_parsed_call_log_records_raises_on_error_when_requested():
    with (
        patch(
            "tracer.utils.vapi_recording.safe_fetch",
            return_value=_FakeResponse(403, b"forbidden"),
        ),
        pytest.raises(CallLogFetchError, match="credentials"),
    ):
        list(
            VapiRecordingService.iter_parsed_call_log_records(
                call_id="vapi-1",
                api_key="bad-key",
                legacy_url=None,
                raise_on_error=True,
            )
        )

    with patch(
        "tracer.utils.vapi_recording.safe_fetch",
        return_value=_FakeResponse(403, b"forbidden"),
    ):
        assert (
            list(
                VapiRecordingService.iter_parsed_call_log_records(
                    call_id="vapi-1",
                    api_key="bad-key",
                    legacy_url=None,
                )
            )
            == []
        )


def test_vapi_iter_parsed_call_log_records_parses_gzip_jsonl():
    raw = gzip.compress(
        (json.dumps({"body": "vapi ok", "severityText": "INFO"}) + "\n").encode("utf-8")
    )
    with patch(
        "tracer.utils.vapi_recording.safe_fetch",
        return_value=_FakeResponse(200, raw),
    ):
        records = list(
            VapiRecordingService.iter_parsed_call_log_records(
                call_id="vapi-2",
                api_key="good-key",
                raise_on_error=True,
            )
        )
    assert records == [{"body": "vapi ok", "severityText": "INFO"}]


def test_retell_iter_call_logs_rejects_oversized_gzip_payload():
    payload = gzip.compress(b"A" * 256)
    service = RetellService(api_key="test-key")
    with (
        patch("tfc.utils.ssrf_httpx.refuse_internal_name"),
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=_FakeResponse(200, payload),
        ),
        patch("tracer.utils.vapi_recording.MAX_AUDIO_FILE_SIZE", 64),
        pytest.raises(CallLogFetchError, match="maximum supported size"),
    ):
        list(
            service.iter_call_logs(
                "https://retell-logs.example.com/call-big.log.gz",
                verify_ssl=True,
            )
        )


def test_vapi_fetch_and_parse_call_logs_supports_default_and_raise_on_error():
    with patch(
        "tracer.utils.vapi_recording.safe_fetch",
        return_value=_FakeResponse(401, b"unauthorized"),
    ):
        assert (
            VapiRecordingService.fetch_and_parse_call_logs(
                call_id="vapi-fp-1",
                api_key="bad-key",
            )
            is None
        )

    with (
        patch(
            "tracer.utils.vapi_recording.safe_fetch",
            return_value=_FakeResponse(401, b"unauthorized"),
        ),
        pytest.raises(CallLogFetchError, match="credentials"),
    ):
        VapiRecordingService.fetch_and_parse_call_logs(
            call_id="vapi-fp-2",
            api_key="bad-key",
            raise_on_error=True,
        )


def _truncated_gzip(text: bytes) -> bytes:
    full = gzip.compress(text * 200)
    return full[: len(full) // 2]


def test_retell_truncated_gzip_raises_sanitized_fetch_error():
    service = RetellService(api_key="test-key")
    with (
        patch("tfc.utils.ssrf_httpx.refuse_internal_name"),
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=_FakeResponse(200, _truncated_gzip(b"INFO line\n")),
        ),
        pytest.raises(CallLogFetchError, match="malformed"),
    ):
        list(
            service.iter_call_logs(
                "https://retell-logs.example.com/call-5.log.gz",
                verify_ssl=True,
            )
        )


def test_vapi_truncated_gzip_raises_sanitized_fetch_error_when_requested():
    body = _truncated_gzip(b'{"body": "x"}\n')
    with (
        patch(
            "tracer.utils.vapi_recording.safe_fetch",
            return_value=_FakeResponse(200, body),
        ),
        pytest.raises(CallLogFetchError, match="malformed"),
    ):
        list(
            VapiRecordingService.iter_parsed_call_log_records(
                call_id=None,
                api_key=None,
                legacy_url="https://storage.vapi.ai/call.log.gz",
                raise_on_error=True,
            )
        )
