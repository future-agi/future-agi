"""Negative unit tests for T17 backend log and persisted event capability leak scanners."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SEED_PATH = Path(__file__).with_name("live_view_seed.py")
_SPEC = importlib.util.spec_from_file_location("live_view_seed_mod", _SEED_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

find_capability_leaks_in_text = _MOD.find_capability_leaks_in_text
find_capability_leaks_in_value = _MOD.find_capability_leaks_in_value
inspect_log_file_for_leaks = _MOD.inspect_log_file_for_leaks

SAMPLE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiJ0ZXN0LXZpZXdlciIsImV4cCI6MTk5OTk5OTk5OX0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
SAMPLE_SENTINEL = "wss://monitor.vapi.example/listen/t17-sentinel-123"


def test_missing_log_file_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.log"
    with pytest.raises(RuntimeError, match="readable backend log file"):
        inspect_log_file_for_leaks(missing, sentinels=(SAMPLE_SENTINEL,))


def test_empty_log_file_fails_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.log"
    empty.write_text("   \n\t  ", encoding="utf-8")
    with pytest.raises(RuntimeError, match="non-empty backend log file"):
        inspect_log_file_for_leaks(empty, sentinels=(SAMPLE_SENTINEL,))


def test_log_scanner_detects_sentinel_capability_key_url_and_jwt(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "backend.log"
    log_file.write_text(
        "\n".join(
            [
                "INFO request started",
                f"WARN leaked sentinel {SAMPLE_SENTINEL}",
                "WARN payload livekit_token=secret-value",
                "WARN ws wss://room.livekit.cloud/rtc?access_token=abc123",
                f"WARN bearer {SAMPLE_JWT}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    byte_count, findings = inspect_log_file_for_leaks(
        log_file, sentinels=(SAMPLE_SENTINEL,)
    )
    assert byte_count > 0
    assert any(item.startswith("sentinel:") for item in findings)
    assert any(item.startswith("capability_key:") for item in findings)
    assert any(item.startswith("capability_url:") for item in findings)
    assert any(item.startswith("jwt:") for item in findings)


def test_event_scanner_detects_jwt_and_urls_under_arbitrary_keys() -> None:
    payload = {
        "stage": "running",
        "opaque_nested": {
            "anything": SAMPLE_JWT,
            "ws_ref": "wss://stream.example/monitor/call-9",
            "deep": [SAMPLE_SENTINEL],
        },
        "livekit_token": "raw-token",
    }
    findings = find_capability_leaks_in_value(payload, sentinels=(SAMPLE_SENTINEL,))
    assert any(item == "jwt:$.opaque_nested.anything" for item in findings)
    assert any(item == "capability_url:$.opaque_nested.ws_ref" for item in findings)
    assert any(item == "sentinel:$.opaque_nested.deep[0]" for item in findings)
    assert any(item == "forbidden_key:$.livekit_token" for item in findings)


def test_clean_logs_and_clean_events_pass(tmp_path: Path) -> None:
    log_file = tmp_path / "clean.log"
    log_file.write_text(
        "2026-12-04T23:00:00Z INFO GET /simulate/v3/test-executions/abc/live/ 200\n",
        encoding="utf-8",
    )
    byte_count, log_findings = inspect_log_file_for_leaks(
        log_file, sentinels=(SAMPLE_SENTINEL,)
    )
    assert byte_count > 0
    assert log_findings == []
    assert (
        find_capability_leaks_in_value(
            {"stage": "running", "scenario_key": "case-001", "turns": 2},
            sentinels=(SAMPLE_SENTINEL,),
        )
        == []
    )


def test_whitespace_padded_hs256_jwt_detected_in_logs_and_events(
    tmp_path: Path,
) -> None:
    import base64

    def b64u(raw: str) -> str:
        return (
            base64.urlsafe_b64encode(raw.encode("utf-8")).rstrip(b"=").decode("ascii")
        )

    # Leading space after opening brace produces header/payload that do NOT start with "eyJ".
    padded_header = b64u('{ "alg": "HS256", "typ": "JWT" }')
    padded_payload = b64u('{ "sub": "viewer-1", "video": { "room": "call-42" } }')
    padded_sig = b64u("0123456789abcdef0123456789abcdef")
    whitespace_jwt = f"{padded_header}.{padded_payload}.{padded_sig}"
    assert not whitespace_jwt.startswith("eyJ")

    log_file = tmp_path / "padded-jwt.log"
    log_file.write_text(f"WARN leaked token {whitespace_jwt}\n", encoding="utf-8")
    byte_count, log_findings = inspect_log_file_for_leaks(
        log_file, sentinels=(SAMPLE_SENTINEL,)
    )
    assert byte_count > 0
    assert any(item.startswith("jwt:") for item in log_findings)

    event_findings = find_capability_leaks_in_value(
        {"stage": "running", "opaque": {"nested_blob": whitespace_jwt}},
        sentinels=(SAMPLE_SENTINEL,),
    )
    assert any(item == "jwt:$.opaque.nested_blob" for item in event_findings)


def test_short_empty_object_payload_hs256_jwt_detected_in_logs_and_events(
    tmp_path: Path,
) -> None:
    import base64
    import hashlib
    import hmac

    def b64u_bytes(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header_seg = b64u_bytes(b'{"alg":"HS256","typ":"JWT"}')
    payload_seg = b64u_bytes(b"{}")
    assert payload_seg == "e30"
    signing_input = f"{header_seg}.{payload_seg}".encode("ascii")
    sig_seg = b64u_bytes(
        hmac.new(b"test-secret", signing_input, hashlib.sha256).digest()
    )
    short_payload_jwt = f"{header_seg}.{payload_seg}.{sig_seg}"

    log_file = tmp_path / "short-payload-jwt.log"
    log_file.write_text(f"WARN leaked token {short_payload_jwt}\n", encoding="utf-8")
    byte_count, log_findings = inspect_log_file_for_leaks(
        log_file, sentinels=(SAMPLE_SENTINEL,)
    )
    assert byte_count > 0
    assert any(item.startswith("jwt:") for item in log_findings)

    event_findings = find_capability_leaks_in_value(
        {"stage": "running", "opaque": {"nested_blob": short_payload_jwt}},
        sentinels=(SAMPLE_SENTINEL,),
    )
    assert any(item == "jwt:$.opaque.nested_blob" for item in event_findings)


def test_camel_case_capability_keys_detected_in_events_and_logs(
    tmp_path: Path,
) -> None:
    payload = {
        "stage": "running",
        "nested": {
            "controlUrl": "https://example.invalid/opaque",
            "monitorUrl": "https://example.invalid/opaque-2",
            "listenUrl": "https://example.invalid/opaque-3",
            "livekitToken": "opaque-token",
        },
    }
    findings = find_capability_leaks_in_value(payload, sentinels=(SAMPLE_SENTINEL,))
    assert "forbidden_key:$.nested.controlUrl" in findings
    assert "forbidden_key:$.nested.monitorUrl" in findings
    assert "forbidden_key:$.nested.listenUrl" in findings
    assert "forbidden_key:$.nested.livekitToken" in findings

    log_file = tmp_path / "camel-keys.log"
    log_file.write_text(
        "INFO exec-123 payload controlUrl=https://example.invalid/a\n"
        'INFO exec-123 payload "monitorUrl": "https://example.invalid/b"\n',
        encoding="utf-8",
    )
    byte_count, log_findings = inspect_log_file_for_leaks(
        log_file, sentinels=(SAMPLE_SENTINEL,), required_execution_id="exec-123"
    )
    assert byte_count > 0
    assert "capability_key:line:1" in log_findings
    assert "capability_key:line:2" in log_findings


def test_https_listen_monitor_control_urls_detected_without_benign_false_positives(
    tmp_path: Path,
) -> None:
    leaked_payload = {
        "urls": [
            "https://aws.vapi.ai/call/call-9/control",
            "https://monitor.vapi.example/calls/call-9",
            "https://api.vapi.ai/v1/listen/call-9",
            "https://room.livekit.cloud/rtc?access_token=secret123",
        ]
    }
    findings = find_capability_leaks_in_value(
        leaked_payload, sentinels=(SAMPLE_SENTINEL,)
    )
    assert findings == [
        "capability_url:$.urls[0]",
        "capability_url:$.urls[1]",
        "capability_url:$.urls[2]",
        "capability_url:$.urls[3]",
    ]

    benign_payload = {
        "recording": "https://storage.example/recordings/combined.mp4",
        "snapshot": "https://app.futureagi.com/simulate/v3/test-executions/exec-1/live/",
    }
    assert (
        find_capability_leaks_in_value(benign_payload, sentinels=(SAMPLE_SENTINEL,))
        == []
    )

    log_file = tmp_path / "https-leak.log"
    log_file.write_text(
        "INFO GET /simulate/v3/test-executions/exec-456/live/ 200\n"
        "WARN control=https://aws.vapi.ai/call/call-9/control\n"
        "WARN monitor=https://monitor.vapi.example/calls/call-9\n",
        encoding="utf-8",
    )
    _, log_findings = inspect_log_file_for_leaks(
        log_file, sentinels=(SAMPLE_SENTINEL,), required_execution_id="exec-456"
    )
    assert "capability_url:line:2" in log_findings
    assert "capability_url:line:3" in log_findings


def test_log_scanner_requires_execution_id_coverage_and_rejects_stale_logs(
    tmp_path: Path,
) -> None:
    stale_log = tmp_path / "stale-backend.log"
    stale_log.write_text(
        "2026-12-05T00:00:00Z INFO GET /simulate/v3/test-executions/old-exec-id/live/ 200\n",
        encoding="utf-8",
    )
    with pytest.raises(
        RuntimeError,
        match="does not contain any lines referencing execution_id=new-exec-id",
    ):
        inspect_log_file_for_leaks(
            stale_log,
            sentinels=(SAMPLE_SENTINEL,),
            required_execution_id="new-exec-id",
        )

    worker_log = tmp_path / "worker.log"
    worker_log.write_text(
        "INFO fake_guest_background_finished job_id=job-999 script=voice_provider_429\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="does not contain any lines referencing"):
        inspect_log_file_for_leaks(
            worker_log,
            sentinels=(SAMPLE_SENTINEL,),
            required_any_of=("exec-missing", "job-missing"),
            log_label="worker",
        )
    worker_bytes, worker_findings = inspect_log_file_for_leaks(
        worker_log,
        sentinels=(SAMPLE_SENTINEL,),
        required_any_of=("exec-999", "job-999"),
        log_label="worker",
    )
    assert worker_bytes > 0
    assert worker_findings == []


def test_delimited_https_listen_monitor_control_urls_in_json_html_and_logs(
    tmp_path: Path,
) -> None:
    json_blob = '{"opaque":"https://aws.vapi.ai/call/call-9/control"}'
    html_blob = '<a href="https://aws.vapi.ai/call/call-9/listen">Listen</a>'
    plain_log_line = "GET https://aws.vapi.ai/call/call-9/monitor status=200"

    assert any(
        f.startswith("capability_url:")
        for f in find_capability_leaks_in_value(json_blob, sentinels=(SAMPLE_SENTINEL,))
    )
    assert any(
        f.startswith("capability_url:")
        for f in find_capability_leaks_in_value(html_blob, sentinels=(SAMPLE_SENTINEL,))
    )
    assert any(
        f.startswith("capability_url:")
        for f in find_capability_leaks_in_value(
            plain_log_line, sentinels=(SAMPLE_SENTINEL,)
        )
    )
    # Benign prefixes like /monitoring, /controller, /listener must not false-positive.
    assert (
        find_capability_leaks_in_value(
            {
                "docs": "https://app.futureagi.com/simulate/monitoring",
                "ctrl": "https://app.futureagi.com/api/controller",
                "lst": "https://app.futureagi.com/api/listener",
            },
            sentinels=(SAMPLE_SENTINEL,),
        )
        == []
    )

    template_literal_line = (
        "const endpoint = `https://provider.example/calls/c-1/monitor`;"
    )
    assert any(
        f.startswith("capability_url:")
        for f in find_capability_leaks_in_value(
            template_literal_line, sentinels=(SAMPLE_SENTINEL,)
        )
    )

    log_file = tmp_path / "delimited-urls.log"
    log_file.write_text(
        f"INFO exec=exec-delim-1 {json_blob}\n"
        f"INFO {html_blob}\n"
        f"INFO {plain_log_line}\n"
        f"INFO {template_literal_line}\n",
        encoding="utf-8",
    )
    _, findings = inspect_log_file_for_leaks(
        log_file,
        sentinels=(SAMPLE_SENTINEL,),
        required_execution_id="exec-delim-1",
    )
    assert "capability_url:line:1" in findings
    assert "capability_url:line:2" in findings
    assert "capability_url:line:3" in findings
    assert "capability_url:line:4" in findings
