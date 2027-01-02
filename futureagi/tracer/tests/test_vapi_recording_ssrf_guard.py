"""Regression tests for VapiRecordingService SSRF pinning and path-segment guards."""

from __future__ import annotations

import gzip
import ipaddress
import json
import socket
from unittest.mock import AsyncMock, patch

import pytest

from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse
from tfc.utils.storage_client import storage_endpoint_address
from tracer.utils.vapi_recording import VapiRecordingService

pytestmark = pytest.mark.unit

BAD_SEGMENTS = [
    "",
    ".",
    "..",
    "../assistant",
    "../../org",
    "cid/extra",
    "cid\\extra",
    "cid?limit=100",
    "cid#frag",
    "cid%2fassistant",
    "cid\r\nX-Injected: 1",
    "cid space",
]


def _addrinfo(ip: str) -> list[tuple]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


class _FakeStreamResponse:
    def __init__(self, status_code: int = 200, content: bytes = b"mp3-bytes") -> None:
        self.status_code = status_code
        self.content = content
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        return None

    def __enter__(self) -> _FakeStreamResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    async def __aenter__(self) -> _FakeStreamResponse:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def iter_bytes(self, chunk_size: int | None = None):
        yield self.content

    async def aiter_bytes(self, chunk_size: int | None = None):
        yield self.content


class _FakeClient:
    def __init__(self, response: _FakeStreamResponse) -> None:
        self._response = response
        self.requests: list[tuple[str, str, dict[str, str] | None]] = []

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def stream(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> _FakeStreamResponse:
        self.requests.append((method, url, headers))
        return self._response


@pytest.mark.parametrize("bad_segment", BAD_SEGMENTS)
def test_build_artifact_url_rejects_traversal_and_invalid_segments(
    bad_segment: str,
) -> None:
    with pytest.raises(ValueError, match="Invalid Vapi call_id"):
        VapiRecordingService.build_artifact_url(bad_segment, "mono-recording")
    with pytest.raises(ValueError, match="Invalid Vapi artifact_type"):
        VapiRecordingService.build_artifact_url("call-1", bad_segment)


@pytest.mark.parametrize("bad_call_id", BAD_SEGMENTS[1:])
@pytest.mark.asyncio
async def test_download_artifact_rejects_traversal_before_creating_client(
    bad_call_id: str,
) -> None:
    with (
        patch("tracer.utils.vapi_recording.pinned_client") as mock_sync,
        patch("tracer.utils.vapi_recording.pinned_async_client") as mock_async,
    ):
        with pytest.raises(ValueError, match="Invalid Vapi call_id"):
            VapiRecordingService.download_artifact_sync(
                bad_call_id, "mono-recording", "key"
            )
        with pytest.raises(ValueError, match="Invalid Vapi call_id"):
            await VapiRecordingService.download_artifact_async(
                bad_call_id, "mono-recording", "key"
            )

    mock_sync.assert_not_called()
    mock_async.assert_not_called()


def test_download_artifact_sync_uses_pinned_client_with_storage_refusal() -> None:
    fake_client = _FakeClient(_FakeStreamResponse(200, b"audio-sync"))
    with (
        patch("tracer.utils.vapi_recording.httpx.Client") as raw_client,
        patch(
            "tracer.utils.vapi_recording.pinned_client", return_value=fake_client
        ) as mock_pinned,
    ):
        out = VapiRecordingService.download_artifact_sync(
            "call-123", "mono-recording", "vapi-key", timeout_seconds=15.0
        )

    assert out == b"audio-sync"
    raw_client.assert_not_called()
    mock_pinned.assert_called_once_with(
        follow_redirects=True,
        timeout=15.0,
        refuse_address=storage_endpoint_address,
    )
    assert fake_client.requests == [
        (
            "GET",
            "https://api.vapi.ai/call/call-123/mono-recording",
            {"Authorization": "Bearer vapi-key"},
        )
    ]


@pytest.mark.asyncio
async def test_download_artifact_async_uses_pinned_async_client_when_none() -> None:
    fake_client = _FakeClient(_FakeStreamResponse(200, b"audio-async"))
    with (
        patch("tracer.utils.vapi_recording.httpx.AsyncClient") as raw_client,
        patch(
            "tracer.utils.vapi_recording.pinned_async_client",
            return_value=fake_client,
        ) as mock_pinned,
    ):
        out = await VapiRecordingService.download_artifact_async(
            "call-123", "mono-recording", "vapi-key", timeout_seconds=20.0
        )

    assert out == b"audio-async"
    raw_client.assert_not_called()
    mock_pinned.assert_called_once_with(
        follow_redirects=True,
        timeout=20.0,
        refuse_address=storage_endpoint_address,
    )


@pytest.mark.asyncio
async def test_download_artifact_async_preserves_caller_supplied_client() -> None:
    caller_client = _FakeClient(_FakeStreamResponse(200, b"caller-audio"))
    with patch("tracer.utils.vapi_recording.pinned_async_client") as mock_pinned:
        out = await VapiRecordingService.download_artifact_async(
            "call-123", "mono-recording", "vapi-key", client=caller_client
        )

    assert out == b"caller-audio"
    mock_pinned.assert_not_called()


@pytest.mark.parametrize(
    ("resolved_ip", "storage_addrs"),
    [
        ("169.254.169.254", set()),
        ("127.0.0.1", set()),
        ("10.0.0.5", set()),
        ("93.184.216.34", {(ipaddress.ip_address("93.184.216.34"), 443)}),
    ],
)
def test_download_artifact_sync_blocks_private_and_storage_ips_without_tcp(
    resolved_ip: str,
    storage_addrs: set[tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]],
) -> None:
    with (
        patch(
            "tfc.utils.ssrf_httpx.socket.getaddrinfo",
            return_value=_addrinfo(resolved_ip),
        ),
        patch(
            "tfc.utils.storage_client._storage_endpoint_addresses",
            return_value=storage_addrs,
        ),
        patch(
            "httpcore.SyncBackend.connect_tcp",
            side_effect=AssertionError("blocked address must not connect"),
        ),
    ):
        with pytest.raises(SsrfBlocked):
            VapiRecordingService.download_artifact_sync(
                "call-123", "mono-recording", "vapi-key"
            )


@pytest.mark.parametrize(
    ("resolved_ip", "storage_addrs"),
    [
        ("169.254.169.254", set()),
        ("127.0.0.1", set()),
        ("10.0.0.5", set()),
        ("93.184.216.34", {(ipaddress.ip_address("93.184.216.34"), 443)}),
    ],
)
@pytest.mark.asyncio
async def test_download_artifact_async_blocks_private_and_storage_ips_without_tcp(
    resolved_ip: str,
    storage_addrs: set[tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]],
) -> None:
    with (
        patch(
            "tfc.utils.ssrf_httpx.anyio.getaddrinfo",
            new=AsyncMock(return_value=_addrinfo(resolved_ip)),
        ),
        patch(
            "tfc.utils.storage_client._storage_endpoint_addresses",
            return_value=storage_addrs,
        ),
        patch(
            "httpcore.AnyIOBackend.connect_tcp",
            new=AsyncMock(
                side_effect=AssertionError("blocked address must not connect")
            ),
        ),
    ):
        with pytest.raises(SsrfBlocked):
            await VapiRecordingService.download_artifact_async(
                "call-123", "mono-recording", "vapi-key"
            )


def test_fetch_call_logs_passes_storage_refusal_and_blocks_private_legacy_url() -> None:
    gz = gzip.compress((json.dumps({"severity": "info"}) + "\n").encode("utf-8"))
    tier1_resp = SsrfResponse(200, {}, gz, "https://api.vapi.ai/call/cid/call-logs")
    with patch(
        "tracer.utils.vapi_recording.safe_fetch", return_value=tier1_resp
    ) as mock_fetch:
        out = VapiRecordingService._fetch_call_logs_content(
            call_id="cid",
            api_key="vapi-key",
            legacy_url=None,
            timeout_seconds=10.0,
            verify_ssl=True,
        )

    assert out == gz
    assert mock_fetch.call_args.kwargs["refuse_address"] is storage_endpoint_address

    tier2_resp = SsrfResponse(200, {}, gz, "https://calllogs.vapi.ai/legacy")
    with patch(
        "tracer.utils.vapi_recording.safe_fetch", return_value=tier2_resp
    ) as mock_fetch:
        out = VapiRecordingService._fetch_call_logs_content(
            call_id=None,
            api_key=None,
            legacy_url="https://calllogs.vapi.ai/legacy",
            timeout_seconds=10.0,
            verify_ssl=True,
        )

    assert out == gz
    assert mock_fetch.call_args.kwargs["refuse_address"] is storage_endpoint_address

    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        blocked = VapiRecordingService._fetch_call_logs_content(
            call_id=None,
            api_key=None,
            legacy_url="http://169.254.169.254/latest/meta-data/",
            timeout_seconds=5.0,
            verify_ssl=True,
        )

    assert blocked is None
    mock_pool.assert_not_called()
