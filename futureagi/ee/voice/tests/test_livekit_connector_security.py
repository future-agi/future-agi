from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ee.voice.services.livekit.bridge.connector import ConnectorConfig
from ee.voice.services.livekit.bridge.livekit_connector import LiveKitBridgeConnector
from simulate.services import livekit_url_policy
from simulate.services.livekit_url_policy import (
    LiveKitUrlRefused,
    create_livekit_aiohttp_session,
)
from tfc.utils.ssrf_guard import SsrfBlocked

_CONNECTOR = "ee.voice.services.livekit.bridge.livekit_connector"


def _make_config(url: str = "wss://livekit.example.com"):
    return ConnectorConfig(
        api_key="lk-key",
        livekit_api_secret="lk-secret",
        assistant_id="my-agent",
        livekit_url=url,
        room_name="room-1",
        call_id="call-1",
    )


@pytest.mark.asyncio
async def test_connect_blocks_private_host_without_leaking_it(monkeypatch):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    connector = LiveKitBridgeConnector(_make_config("wss://169.254.169.254/livekit"))
    with patch(f"{_CONNECTOR}.LiveKitAPI") as livekit_api:
        with pytest.raises(LiveKitUrlRefused) as exc_info:
            await connector.connect()

    assert isinstance(exc_info.value, SsrfBlocked)
    assert "169.254.169.254" not in str(exc_info.value)
    livekit_api.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_failure_message_has_no_url_or_raw_error():
    connector = LiveKitBridgeConnector(_make_config("wss://secret.internal.example"))
    fake_api = MagicMock()
    fake_api.room.create_room = AsyncMock(return_value=None)
    fake_api.agent_dispatch.create_dispatch = AsyncMock(
        side_effect=RuntimeError("twirp 500 internal details xyz")
    )
    fake_api.aclose = AsyncMock(return_value=None)
    fake_session = MagicMock()
    fake_session.close = AsyncMock(return_value=None)
    target = SimpleNamespace(http_base="https://secret.internal.example", plain=False)

    with (
        patch(f"{_CONNECTOR}.validate_livekit_call_url", return_value=target),
        patch(
            f"{_CONNECTOR}.create_livekit_aiohttp_session", return_value=fake_session
        ),
        patch(f"{_CONNECTOR}.LiveKitAPI", return_value=fake_api),
    ):
        with pytest.raises(RuntimeError) as exc_info:
            await connector.connect()

    msg = str(exc_info.value)
    assert "secret.internal.example" not in msg
    assert "twirp 500" not in msg
    assert exc_info.value.__cause__ is None


@pytest.mark.asyncio
async def test_livekit_session_refuses_redirects():
    session = create_livekit_aiohttp_session(allow_private=False, plain=False)
    try:
        hooks = [
            hook
            for trace in session.trace_configs
            for hook in trace.on_request_redirect
        ]
    finally:
        await session.close()

    assert livekit_url_policy._refuse_redirect in hooks
