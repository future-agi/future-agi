from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ee.voice.services.livekit.bridge.livekit_connector import (
    _FIXED_LIVEKIT_CONNECT_ERROR,
    LiveKitBridgeConnector,
    _no_redirect_session,
)
from tfc.utils.ssrf_guard import SsrfBlocked


def _make_config(url: str = "wss://livekit.example.com"):
    return SimpleNamespace(
        api_key="lk-key",
        livekit_api_secret="lk-secret",
        assistant_id="my-agent",
        livekit_url=url,
        room_name="room-1",
        call_id="call-1",
    )


@pytest.mark.asyncio
async def test_connect_blocks_private_host_with_fixed_message():
    connector = LiveKitBridgeConnector(_make_config("wss://169.254.169.254/livekit"))
    with patch(
        "ee.voice.services.livekit.bridge.livekit_connector.assert_url_host_public",
        side_effect=SsrfBlocked("private ip"),
    ):
        with pytest.raises(RuntimeError) as exc_info:
            await connector.connect()

    msg = str(exc_info.value)
    assert msg == _FIXED_LIVEKIT_CONNECT_ERROR
    assert "169.254.169.254" not in msg
    assert "private ip" not in msg


@pytest.mark.asyncio
async def test_dispatch_failure_returns_fixed_message_without_url_or_raw_error():
    connector = LiveKitBridgeConnector(_make_config("wss://secret.internal.example"))
    fake_api = MagicMock()
    fake_api.room.create_room = AsyncMock(return_value=None)
    fake_api.agent_dispatch.create_dispatch = AsyncMock(
        side_effect=RuntimeError("twirp 500 internal details xyz")
    )
    fake_api.aclose = AsyncMock(return_value=None)

    with (
        patch(
            "ee.voice.services.livekit.bridge.livekit_connector.assert_url_host_public"
        ),
        patch(
            "ee.voice.services.livekit.bridge.livekit_connector._no_redirect_session",
            return_value=MagicMock(),
        ),
        patch(
            "ee.voice.services.livekit.bridge.livekit_connector.LiveKitAPI",
            return_value=fake_api,
        ),
    ):
        with pytest.raises(RuntimeError) as exc_info:
            await connector.connect()

    msg = str(exc_info.value)
    assert msg == _FIXED_LIVEKIT_CONNECT_ERROR
    assert "secret.internal.example" not in msg
    assert "twirp 500" not in msg


@pytest.mark.asyncio
async def test_no_redirect_session_forces_allow_redirects_false():
    session = _no_redirect_session()
    captured = {}

    async def fake_request(method, url, *args, **kwargs):
        captured.update(kwargs)
        return MagicMock(status=302)

    # Wrap the underlying request after capturing our override behavior
    try:
        with patch.object(
            type(session), "_request", new=fake_request
        ):
            # Re-create to bind wrapper around patched base method
            wrapped = _no_redirect_session()
            try:
                await wrapped._request("GET", "https://example.com", allow_redirects=True)
            finally:
                await wrapped.close()
    finally:
        await session.close()

    assert captured.get("allow_redirects") is False
