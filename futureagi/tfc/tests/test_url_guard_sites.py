"""Regression tests for outbound URL guard usage and refused-address checks."""

import socket
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ee.voice.services.voice_engine import VoiceServiceBlueprint
from simulate.temporal.utils.async_storage import (
    DOWNLOAD_TIMEOUT,
    MAX_AUDIO_FILE_SIZE,
    convert_audio_url_to_s3_async_with_size,
    convert_audio_url_to_s3_sync,
    download_audio_from_url_async,
)
from tfc.utils.ssrf_guard import BodyTooLarge, SsrfBlocked, SsrfResponse
from tfc.utils.ssrf_httpx import (
    _async_pinned_addresses,
    check_outbound_url,
    pinned_address,
    pinned_async_client,
    pinned_client,
)
from tfc.utils.storage_client import storage_endpoint_address


class _DummyVoiceEngine(VoiceServiceBlueprint):
    def validate_api_key(self, *args, **kwargs):
        raise NotImplementedError

    def fetch_and_store_call_data(self, *args, **kwargs):
        raise NotImplementedError

    def iter_call_logs(self, *args, **kwargs):
        raise NotImplementedError

    def normalize_call_data(self, *args, **kwargs):
        raise NotImplementedError

    def get_normalized_transcript_data(self, *args, **kwargs):
        raise NotImplementedError

    def extract_and_persist_recordings(self, *args, **kwargs):
        raise NotImplementedError

    def extract_costs(self, *args, **kwargs):
        raise NotImplementedError

    def persist_audio_to_s3(self, *args, **kwargs):
        raise NotImplementedError

    def initiate_outbound_call(self, *args, **kwargs):
        raise NotImplementedError

    def get_customer_metrics(self, *args, **kwargs):
        raise NotImplementedError

    def find_client_call(self, *args, **kwargs):
        raise NotImplementedError

    def get_call(self, *args, **kwargs):
        raise NotImplementedError

    async def get_call_async(self, *args, **kwargs):
        raise NotImplementedError

    def initiate_inbound_call(self, *args, **kwargs):
        raise NotImplementedError

    def end_call(self, *args, **kwargs):
        raise NotImplementedError

    def get_recording_urls(self, *args, **kwargs):
        raise NotImplementedError


@pytest.mark.unit
@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:9000/audio.wav",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal.mp3",
    ],
)
def test_voice_engine_url_reachable_refuses_private_addresses_without_connecting(
    blocked_url,
):
    engine = _DummyVoiceEngine()
    with (
        patch("requests.head") as mock_head,
        patch("requests.get") as mock_get,
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool,
    ):
        assert engine._is_url_reachable(blocked_url) is False
    mock_head.assert_not_called()
    mock_get.assert_not_called()
    mock_pool.assert_not_called()


@pytest.mark.unit
def test_voice_engine_url_reachable_uses_guarded_head_and_bounded_get_fallback():
    engine = _DummyVoiceEngine()
    with (
        patch("requests.head") as mock_head,
        patch("requests.get") as mock_get,
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            return_value=SsrfResponse(200, {}, b"", "https://media.example/a.wav"),
        ) as fetch,
    ):
        assert engine._is_url_reachable("https://media.example/a.wav") is True
    mock_head.assert_not_called()
    mock_get.assert_not_called()
    fetch.assert_called_once_with(
        "https://media.example/a.wav",
        method="HEAD",
        timeout=5,
        follow_redirects=True,
        refuse_address=storage_endpoint_address,
    )

    with patch(
        "tfc.utils.ssrf_guard.safe_fetch",
        side_effect=[
            SsrfResponse(405, {}, b"", "https://media.example/a.wav"),
            BodyTooLarge("exceeds 65536 byte limit"),
        ],
    ) as fetch_fallback:
        assert engine._is_url_reachable("https://media.example/a.wav") is True
    assert fetch_fallback.call_count == 2
    assert fetch_fallback.call_args_list[1].kwargs["method"] == "GET"
    assert fetch_fallback.call_args_list[1].kwargs["headers"] == {"Range": "bytes=0-0"}
    assert fetch_fallback.call_args_list[1].kwargs["max_bytes"] == 64 * 1024
    assert (
        fetch_fallback.call_args_list[1].kwargs["refuse_address"]
        is storage_endpoint_address
    )

    with patch(
        "tfc.utils.ssrf_guard.safe_fetch",
        side_effect=[
            SsrfResponse(405, {}, b"", "https://media.example/missing.wav"),
            SsrfResponse(404, {}, b"", "https://media.example/missing.wav"),
        ],
    ):
        assert engine._is_url_reachable("https://media.example/missing.wav") is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:9000/bucket/recording.wav",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.20.0.10/recording.mp3",
    ],
)
def test_sync_audio_rehost_refuses_private_addresses_without_connecting(blocked_url):
    storage_client = Mock()
    storage_client.stat_object.side_effect = Exception("not found")
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch("requests.get") as mock_requests_get,
        patch(
            "simulate.temporal.utils.async_storage._is_fagi_storage_url",
            return_value=False,
        ),
        patch(
            "tfc.utils.storage_client.get_storage_client",
            return_value=storage_client,
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool,
        patch("tfc.utils.storage.upload_audio_to_s3") as mock_upload,
    ):
        url, size = convert_audio_url_to_s3_sync(
            "call-1",
            blocked_url,
            "recording",
            provider="retell",
            project_id="proj-1",
        )
    assert (url, size) == (blocked_url, 0)
    mock_requests_get.assert_not_called()
    mock_pool.assert_not_called()
    mock_upload.assert_not_called()


@pytest.mark.unit
def test_sync_audio_rehost_uses_safe_fetch_and_handles_body_too_large():
    storage_client = Mock()
    storage_client.stat_object.side_effect = Exception("not found")
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch(
            "simulate.temporal.utils.async_storage._is_fagi_storage_url",
            return_value=False,
        ),
        patch(
            "tfc.utils.storage_client.get_storage_client",
            return_value=storage_client,
        ),
        patch(
            "simulate.temporal.utils.async_storage._detected_audio_extension",
            return_value=".wav",
        ),
        patch(
            "simulate.temporal.utils.async_storage.safe_fetch",
            return_value=SsrfResponse(
                200, {}, wav_bytes, "https://cdn.example/audio.wav"
            ),
        ) as mock_fetch,
        patch(
            "tfc.utils.storage.upload_audio_to_s3",
            return_value="https://storage.example/rehosted.wav",
        ) as mock_upload,
    ):
        url, size = convert_audio_url_to_s3_sync(
            "call-2",
            "https://cdn.example/audio.wav",
            "recording",
            provider="retell",
            project_id="proj-1",
        )
    assert (url, size) == ("https://storage.example/rehosted.wav", len(wav_bytes))
    mock_fetch.assert_called_once_with(
        "https://cdn.example/audio.wav",
        method="GET",
        timeout=DOWNLOAD_TIMEOUT,
        follow_redirects=True,
        max_bytes=MAX_AUDIO_FILE_SIZE,
        refuse_address=storage_endpoint_address,
    )
    mock_upload.assert_called_once()

    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch(
            "simulate.temporal.utils.async_storage._is_fagi_storage_url",
            return_value=False,
        ),
        patch(
            "tfc.utils.storage_client.get_storage_client",
            return_value=storage_client,
        ),
        patch(
            "simulate.temporal.utils.async_storage.safe_fetch",
            side_effect=BodyTooLarge("too big"),
        ),
        patch("tfc.utils.storage.upload_audio_to_s3") as mock_upload_large,
    ):
        url, size = convert_audio_url_to_s3_sync(
            "call-3",
            "https://cdn.example/huge.wav",
            "recording",
            provider="retell",
            project_id="proj-1",
        )
    assert (url, size) == ("https://cdn.example/huge.wav", 0)
    mock_upload_large.assert_not_called()


@pytest.mark.unit
def test_pinned_client_and_address_refuse_configured_address_and_port():
    storage_ip = "93.184.216.34"
    other_ip = "93.184.216.35"

    def refuse_storage(address: str, port: int) -> bool:
        return address == storage_ip and port == 9000

    # Passing refuse_address without a port fails closed.
    with pytest.raises(ValueError, match="port is required"):
        pinned_address(storage_ip, refuse_address=refuse_storage)

    # Port 0 is rejected rather than falling back to default port.
    with pytest.raises(SsrfBlocked, match="port is invalid"):
        check_outbound_url(
            f"http://{storage_ip}:0/object", refuse_address=refuse_storage
        )

    # IP literal refused on matching port, allowed on another port.
    with pytest.raises(SsrfBlocked, match="refused address"):
        pinned_address(storage_ip, refuse_address=refuse_storage, port=9000)
    assert (
        pinned_address(storage_ip, refuse_address=refuse_storage, port=443)
        == storage_ip
    )

    # Multi-record DNS resolution refuses if ANY record matches refuse_address.
    fake_infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (other_ip, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (storage_ip, 0)),
    ]
    with patch("tfc.utils.ssrf_httpx.socket.getaddrinfo", return_value=fake_infos):
        with pytest.raises(SsrfBlocked, match="refused address"):
            pinned_address(
                "multi.example.com", refuse_address=refuse_storage, port=9000
            )
        with pytest.raises(SsrfBlocked, match="refused address"):
            check_outbound_url(
                "http://multi.example.com:9000/object",
                refuse_address=refuse_storage,
            )
        check_outbound_url(
            "https://multi.example.com/object",
            refuse_address=refuse_storage,
        )

    # Sync pinned_client backend blocks before calling inner connect_tcp.
    with pinned_client(refuse_address=refuse_storage) as client:
        backend = client._transport._pool._network_backend
        with patch.object(
            backend._inner,
            "connect_tcp",
            side_effect=AssertionError("refused address must not connect"),
        ):
            with pytest.raises(SsrfBlocked, match="refused address"):
                backend.connect_tcp(storage_ip, 9000)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_pinned_async_client_and_audio_download_refuse_configured_address():
    storage_ip = "93.184.216.34"
    other_ip = "93.184.216.35"
    seen_checks: list[tuple[str, int]] = []

    def refuse_storage(address: str, port: int) -> bool:
        seen_checks.append((address, port))
        return address == storage_ip and port == 9000

    # Passing refuse_address without port fails closed.
    with pytest.raises(ValueError, match="port is required"):
        await _async_pinned_addresses(storage_ip, False, refuse_address=refuse_storage)

    # Passing refuse_address with pinned=False fails closed.
    with pytest.raises(ValueError, match="pinned=True"):
        await download_audio_from_url_async(
            f"http://{storage_ip}:9000/bucket/audio.wav",
            max_retries=1,
            pinned=False,
            refuse_address=refuse_storage,
        )

    # Direct IP literal refusal on matching port, allowed on non-matching port.
    with pytest.raises(SsrfBlocked, match="refused address"):
        await _async_pinned_addresses(
            storage_ip, False, refuse_address=refuse_storage, port=9000
        )
    assert await _async_pinned_addresses(
        storage_ip, False, refuse_address=refuse_storage, port=443
    ) == [storage_ip]

    # Multi-record async DNS resolution refuses if ANY record matches.
    fake_infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (other_ip, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (storage_ip, 0)),
    ]
    with patch(
        "tfc.utils.ssrf_httpx.anyio.getaddrinfo",
        new=AsyncMock(return_value=fake_infos),
    ):
        with pytest.raises(SsrfBlocked, match="refused address"):
            await _async_pinned_addresses(
                "multi.example.com", False, refuse_address=refuse_storage, port=9000
            )

    # Async pinned_async_client backend and download_audio_from_url_async refuse before connect.
    async with pinned_async_client(refuse_address=refuse_storage) as client:
        backend = client._transport._pool._network_backend
        with patch.object(
            backend._inner,
            "connect_tcp",
            side_effect=AssertionError("refused address must not connect"),
        ):
            with pytest.raises(SsrfBlocked, match="refused address"):
                await backend.connect_tcp(storage_ip, 9000)

    seen_checks.clear()
    with pytest.raises(SsrfBlocked, match="refused address"):
        await download_audio_from_url_async(
            f"http://{storage_ip}:9000/bucket/audio.wav",
            max_retries=3,
            pinned=True,
            refuse_address=refuse_storage,
        )
    # Permanent SsrfBlocked fails fast on the first attempt without retrying.
    assert seen_checks == [(storage_ip, 9000)]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_async_audio_rehost_wires_storage_endpoint_refusal():
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch(
            "simulate.temporal.utils.async_storage._is_fagi_storage_url",
            return_value=False,
        ),
        patch(
            "simulate.temporal.utils.async_storage._existing_rehosted_audio",
            return_value=None,
        ),
        patch("tfc.utils.ssrf_guard.assert_url_host_public"),
        patch(
            "simulate.temporal.utils.async_storage.download_audio_from_url_async",
            new=AsyncMock(return_value=wav_bytes),
        ) as mock_dl,
        patch(
            "simulate.temporal.utils.async_storage._detected_audio_extension",
            return_value=".wav",
        ),
        patch(
            "tfc.utils.storage.upload_audio_to_s3",
            return_value="https://storage.example/rehosted-async.wav",
        ) as mock_upload,
    ):
        url, size = await convert_audio_url_to_s3_async_with_size(
            "call-async-1",
            "https://cdn.example/audio.wav",
            "recording",
            provider="retell",
            project_id="proj-1",
        )
    assert (url, size) == ("https://storage.example/rehosted-async.wav", len(wav_bytes))
    mock_dl.assert_awaited_once()
    assert mock_dl.call_args.kwargs["pinned"] is True
    assert mock_dl.call_args.kwargs["refuse_address"] is storage_endpoint_address
    mock_upload.assert_called_once()


@pytest.mark.unit
def test_voice_and_sync_rehost_refuse_configured_storage_endpoint_without_connecting():
    storage_ip = "93.184.216.34"
    storage_url = f"http://{storage_ip}:9000/bucket/audio.wav"
    engine = _DummyVoiceEngine()
    storage_client = Mock()
    storage_client.stat_object.side_effect = Exception("not found")

    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch(
            "tfc.utils.storage_client._storage_endpoint_addresses",
            return_value={(__import__("ipaddress").ip_address(storage_ip), 9000)},
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool,
        patch(
            "simulate.temporal.utils.async_storage._is_fagi_storage_url",
            return_value=False,
        ),
        patch(
            "tfc.utils.storage_client.get_storage_client",
            return_value=storage_client,
        ),
        patch("tfc.utils.storage.upload_audio_to_s3") as mock_upload,
    ):
        assert engine._is_url_reachable(storage_url) is False
        url, size = convert_audio_url_to_s3_sync(
            "call-storage-1",
            storage_url,
            "recording",
            provider="retell",
            project_id="proj-1",
        )

    assert (url, size) == (storage_url, 0)
    mock_pool.assert_not_called()
    mock_upload.assert_not_called()
