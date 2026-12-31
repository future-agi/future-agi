"""Regression tests for VapiService SSRF, host-boundary, and path-segment guards."""

from __future__ import annotations

import ipaddress
import socket
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from structlog.testing import capture_logs

from ee.voice.services.types.voice import EndCallInput, PersistAudioInput
from ee.voice.services.vapi_service import (
    VAPI_END_CALL_BODY,
    VAPI_END_CALL_MAX_RESPONSE_BYTES,
    VAPI_END_CALL_TIMEOUT_SECONDS,
    VapiCallIdentityError,
    VapiService,
)
from tfc.utils.ssrf_guard import BodyTooLarge, SsrfBlocked, SsrfResponse
from tfc.utils.storage_client import storage_endpoint_address

pytestmark = pytest.mark.unit


def _service(base_url: str = "https://api.vapi.ai") -> VapiService:
    with patch.dict(
        "os.environ",
        {"VAPI_API_KEY": "test-key", "VAPI_API_BASE_URL": base_url},
    ):
        return VapiService(api_key="test-key")


def _addrinfo(ip: str) -> list[tuple]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


def _response(status_code: int = 200, payload: dict | None = None) -> Mock:
    resp = Mock(status_code=status_code, text="{}")
    resp.content = b"{}"
    resp.json.return_value = payload if payload is not None else {}
    return resp


def _module_thread_tracker() -> tuple[SimpleNamespace, list[threading.Thread]]:
    """Return a module-local threading stub that tracks only VapiService threads.

    Patching ``ee.voice.services.vapi_service.threading`` avoids mutating the
    process-global ``threading.Thread`` used by ``safe_fetch``'s DNS resolver
    thread pool.
    """
    end_call_threads: list[threading.Thread] = []

    def _spawn(*args, **kwargs) -> threading.Thread:
        thread = threading.Thread(*args, **kwargs)
        end_call_threads.append(thread)
        return thread

    return SimpleNamespace(Thread=_spawn), end_call_threads


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://aws-us-west-2.vapi.ai/call-1/control",
        "file:///etc/passwd",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1:9000/bucket/key",
        "https://10.0.0.5/internal",
        "https://[::1]/control",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://localhost/control",
        "https://redis/control",
        "https://backend.default.svc.cluster.local/control",
        "https://evilvapi.ai/call-1/control",
        "https://vapi.ai.evil.example/call-1/control",
        "https://attacker.example/call-1/control",
        "https://user:pass@aws-us-west-2.vapi.ai/call-1/control",
        "https://vapi.ai@169.254.169.254/latest/meta-data/",
        "https://aws-us-west-2.vapi.ai:0/call-1/control",
        "https://aws-us-west-2.vapi.ai:99999/call-1/control",
        "https://aws-us-west-2.vapi.ai/call-1/control\r\nX-Injected: 1",
        "https://aws-us-west-2.vapi.ai\\@attacker.example/control",
        " https://aws-us-west-2.vapi.ai/call-1/control ",
    ],
)
def test_delete_call_refuses_disallowed_control_urls_before_spawning_thread(
    blocked_url: str,
) -> None:
    service = _service()
    fake_thread = Mock()
    with (
        patch("requests.post") as mock_post,
        patch("tfc.utils.ssrf_guard.safe_fetch") as mock_fetch,
        patch(
            "ee.voice.services.vapi_service.threading",
            SimpleNamespace(Thread=fake_thread),
        ),
    ):
        with pytest.raises(SsrfBlocked):
            service.delete_call(blocked_url)

    mock_post.assert_not_called()
    mock_fetch.assert_not_called()
    fake_thread.assert_not_called()


def test_end_call_refuses_malicious_control_url_in_provider_payload() -> None:
    service = _service()
    payload = {"monitor": {"controlUrl": "http://169.254.169.254/latest/meta-data/"}}
    fake_thread = Mock()
    with (
        patch("requests.post") as mock_post,
        patch(
            "ee.voice.services.vapi_service.threading",
            SimpleNamespace(Thread=fake_thread),
        ),
    ):
        with pytest.raises(SsrfBlocked):
            service.end_call(EndCallInput(provider_call_payload=payload))

    mock_post.assert_not_called()
    fake_thread.assert_not_called()


@pytest.mark.parametrize(
    ("resolved_ip", "storage_addrs"),
    [
        ("169.254.169.254", set()),
        ("127.0.0.1", set()),
        ("10.0.0.5", set()),
        ("93.184.216.34", {(ipaddress.ip_address("93.184.216.34"), 443)}),
    ],
)
def test_delete_call_blocks_vapi_host_resolving_to_private_or_storage_ip(
    resolved_ip: str,
    storage_addrs: set[tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]],
) -> None:
    service = _service()
    secret_token = "secret-control-token-9911"
    control_url = f"https://aws-us-west-2.vapi.ai/call-1/control?token={secret_token}"
    threading_stub, end_call_threads = _module_thread_tracker()

    with (
        patch("requests.post") as mock_post,
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool,
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=_addrinfo(resolved_ip),
        ),
        patch(
            "tfc.utils.storage_client._storage_endpoint_addresses",
            return_value=storage_addrs,
        ),
        patch("ee.voice.services.vapi_service.threading", threading_stub),
        capture_logs() as events,
    ):
        assert service.delete_call(control_url) is True
        assert end_call_threads
        for thread in end_call_threads:
            thread.join(timeout=5)
            assert not thread.is_alive()

    mock_post.assert_not_called()
    mock_pool.assert_not_called()
    assert any(e.get("event") == "vapi_end_call_blocked" for e in events)
    assert secret_token not in repr(events)


def test_delete_call_uses_safe_fetch_and_redacts_control_url_in_logs() -> None:
    service = _service()
    secret_token = "secret-live-control-token"
    control_url = (
        "https://aws-us-west-2-production1-phone-call-websocket.vapi.ai"
        f"/call-123/control?token={secret_token}"
    )
    threading_stub, end_call_threads = _module_thread_tracker()

    with (
        patch("requests.post") as mock_post,
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=SsrfResponse(200, {}, b'{"ok": true}', control_url),
        ) as mock_fetch,
        patch("ee.voice.services.vapi_service.threading", threading_stub),
        capture_logs() as events,
    ):
        assert service.delete_call(control_url) is True
        assert end_call_threads
        for thread in end_call_threads:
            thread.join(timeout=5)
            assert not thread.is_alive()

    mock_post.assert_not_called()
    mock_fetch.assert_called_once_with(
        control_url,
        method="POST",
        headers={"content-type": "application/json"},
        body=VAPI_END_CALL_BODY,
        timeout=VAPI_END_CALL_TIMEOUT_SECONDS,
        total_timeout=VAPI_END_CALL_TIMEOUT_SECONDS,
        max_bytes=VAPI_END_CALL_MAX_RESPONSE_BYTES,
        allowed_schemes=("https",),
        follow_redirects=False,
        refuse_address=storage_endpoint_address,
    )
    rendered_logs = repr(events)
    assert secret_token not in rendered_logs
    assert "call-123/control" not in rendered_logs
    expected_redacted = (
        "https://aws-us-west-2-production1-phone-call-websocket.vapi.ai/[redacted]"
    )
    assert any(
        e.get("event") == "vapi_end_call_initiated"
        and e.get("control_url") == expected_redacted
        for e in events
    )


@pytest.mark.parametrize(
    "exc",
    [TimeoutError("deadline exceeded"), BodyTooLarge("body exceeds limit")],
)
def test_delete_call_handles_safe_fetch_timeout_and_body_too_large(
    exc: Exception,
) -> None:
    service = _service()
    secret_token = "secret-timeout-token"
    control_url = f"https://aws-us-west-2.vapi.ai/call-1/control?token={secret_token}"
    threading_stub, end_call_threads = _module_thread_tracker()

    with (
        patch("tfc.utils.ssrf_guard.safe_fetch", side_effect=exc),
        patch("ee.voice.services.vapi_service.threading", threading_stub),
        capture_logs() as events,
    ):
        assert service.delete_call(control_url) is True
        assert end_call_threads
        for thread in end_call_threads:
            thread.join(timeout=5)
            assert not thread.is_alive()

    assert not any(e.get("event") == "vapi_end_call_error" for e in events)
    assert secret_token not in repr(events)


def test_delete_call_allows_configured_vapi_base_url_host_only() -> None:
    service = _service(base_url="https://vapi.example")
    control_url = "https://vapi.example/call-1/control"
    threading_stub, end_call_threads = _module_thread_tracker()

    with (
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=SsrfResponse(200, {}, b"{}", control_url),
        ) as mock_fetch,
        patch("ee.voice.services.vapi_service.threading", threading_stub),
    ):
        assert service.delete_call(control_url) is True
        assert end_call_threads
        for thread in end_call_threads:
            thread.join(timeout=5)
            assert not thread.is_alive()

    mock_fetch.assert_called_once()
    with pytest.raises(SsrfBlocked):
        service.delete_call("https://other.example/call-1/control")


@pytest.mark.parametrize(
    "lookalike_url",
    [
        "https://evilvapi.ai/recordings/rec.mp3",
        "https://vapi.ai.evil.example/recordings/rec.mp3",
    ],
)
def test_persist_audio_to_s3_ignores_lookalike_vapi_host_suffixes(
    lookalike_url: str,
) -> None:
    service = _service()
    with (
        patch(
            "tracer.utils.vapi_recording.VapiRecordingService.download_artifact_sync"
        ) as mock_auth,
        patch("ee.voice.services.vapi_service.download_audio_from_url") as mock_dl,
        patch("ee.voice.services.vapi_service.upload_audio_to_s3") as mock_upload,
    ):
        out = service.persist_audio_to_s3(
            PersistAudioInput(
                audio_url=lookalike_url,
                call_id="call-1",
                url_type="recording",
            )
        )

    assert out == lookalike_url
    mock_auth.assert_not_called()
    mock_dl.assert_not_called()
    mock_upload.assert_not_called()


@pytest.mark.parametrize(
    "vapi_url",
    [
        "https://storage.vapi.ai/recordings/rec.mp3",
        "https://vapi.ai/recordings/rec.mp3",
    ],
)
def test_persist_audio_to_s3_accepts_vapi_apex_and_subdomains(vapi_url: str) -> None:
    service = _service()
    with (
        patch(
            "tracer.utils.vapi_recording.VapiRecordingService.download_artifact_sync",
            return_value=b"mp3-bytes",
        ) as mock_auth,
        patch(
            "ee.voice.services.vapi_service.upload_audio_to_s3",
            return_value="https://bucket.s3.amazonaws.com/rehosted.mp3",
        ) as mock_upload,
    ):
        out = service.persist_audio_to_s3(
            PersistAudioInput(
                audio_url=vapi_url,
                call_id="call-1",
                url_type="recording",
            )
        )

    assert out == "https://bucket.s3.amazonaws.com/rehosted.mp3"
    mock_auth.assert_called_once()
    mock_upload.assert_called_once()


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        ".",
        "..",
        "../call",
        "../../org",
        "ast-1/extra",
        "ast-1\\extra",
        "ast-1?limit=100",
        "ast-1#frag",
        "ast-1%2fcall",
        "ast-1\r\nX: 1",
        "ast-1 space",
    ],
)
def test_by_id_endpoints_reject_path_traversal_without_network_calls(
    bad_id: str,
) -> None:
    service = _service()
    with (
        patch("requests.get") as mock_get,
        patch("requests.patch") as mock_patch,
        patch("requests.delete") as mock_delete,
    ):
        with pytest.raises(VapiCallIdentityError):
            service.fetch_call(bad_id, max_attempts=1)
        with pytest.raises(ValueError):
            service.update_call(bad_id, status="ended")
        with pytest.raises(ValueError):
            service.get_phone_number(bad_id)
        with pytest.raises(ValueError):
            service.get_assistant(bad_id)
        with pytest.raises(ValueError):
            service.update_assistant(bad_id, name="updated")
        with pytest.raises(ValueError):
            service.delete_assistant(bad_id)
        with pytest.raises(ValueError):
            service.assign_assistant_to_phone(bad_id, "ast-1")
        assert service.get_chat_session(bad_id) is None

    mock_get.assert_not_called()
    mock_patch.assert_not_called()
    mock_delete.assert_not_called()


def test_by_id_endpoints_happy_path_preserve_requests_and_disable_redirects() -> None:
    service = _service()
    with (
        patch(
            "requests.get",
            side_effect=[
                _response(200, {"id": "call-1"}),
                _response(200, {"id": "pn-1"}),
                _response(200, {"id": "ast-1"}),
                _response(
                    200,
                    {
                        "id": "sess-1",
                        "name": "Test session",
                        "status": "active",
                        "assistantId": "ast-1",
                        "messages": [],
                    },
                ),
                _response(200, {}),
            ],
        ) as mock_get,
        patch(
            "requests.patch",
            side_effect=[
                _response(200, {"id": "call-1"}),
                _response(200, {"id": "ast-1"}),
                _response(200, {"id": "pn-1"}),
            ],
        ) as mock_patch,
        patch("requests.delete", return_value=_response(200, {})) as mock_delete,
    ):
        assert service.fetch_call("call-1", max_attempts=1) == {"id": "call-1"}
        assert service.get_phone_number("pn-1") == {"id": "pn-1"}
        assert service.get_assistant("ast-1") == {"id": "ast-1"}
        session = service.get_chat_session("sess-1")
        assert session is not None and session.id == "sess-1"
        assert service.validate_api_key() is True
        assert service.update_call("call-1", status="ended") == {"id": "call-1"}
        assert service.update_assistant("ast-1", name="ok") == {"id": "ast-1"}
        assert service.assign_assistant_to_phone("pn-1", "ast-1") == {"id": "pn-1"}
        assert service.delete_assistant("ast-1") is True

    assert [call.args[0] for call in mock_get.call_args_list] == [
        "https://api.vapi.ai/call/call-1",
        "https://api.vapi.ai/phone-number/pn-1",
        "https://api.vapi.ai/assistant/ast-1",
        "https://api.vapi.ai/session/sess-1",
        "https://api.vapi.ai/call",
    ]
    assert [call.args[0] for call in mock_patch.call_args_list] == [
        "https://api.vapi.ai/call/call-1",
        "https://api.vapi.ai/assistant/ast-1",
        "https://api.vapi.ai/phone-number/pn-1",
    ]
    assert mock_delete.call_args.args[0] == "https://api.vapi.ai/assistant/ast-1"
    for mock_fn in (mock_get, mock_patch, mock_delete):
        for call in mock_fn.call_args_list:
            assert call.kwargs.get("allow_redirects") is False
