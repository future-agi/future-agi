"""The WebRTC bridge must stop when the configured max duration is reached.

Previously the max-duration timer just returned, which does not cancel the
other tasks in the TaskGroup, so the audio pumps kept running and neither the
provider session nor our room was disconnected at the limit.
"""

import asyncio
import sys
import types
from unittest.mock import AsyncMock

import pytest

from simulate.temporal.types.activities import RunBridgeInput

from ee.voice.services.livekit.bridge import connector as connector_module
from ee.voice.temporal.activities import bridge


class _FakeConnector:
    """Provider side that produces audio forever and never hangs up."""

    is_agent_ready = True

    def __init__(self, config):
        self.connect = AsyncMock()
        self.send_audio = AsyncMock()
        self.disconnect = AsyncMock()

    async def recv_audio(self):
        while True:
            await asyncio.sleep(0.01)
            yield b"\x00\x00" * 480, bridge.ROOM_SAMPLE_RATE


class _FakeRoom:
    """Our room: connects fine and never disconnects on its own."""

    instances: list = []

    def __init__(self):
        self.remote_participants = {}
        self.local_participant = types.SimpleNamespace(publish_track=AsyncMock())
        self.connect = AsyncMock()
        self.disconnect = AsyncMock()
        _FakeRoom.instances.append(self)

    def on(self, _event):
        return lambda fn: fn


class _FakeToken:
    def __init__(self, *_args):
        pass

    def __getattr__(self, name):
        if name.startswith("with_"):
            return lambda *_a, **_k: self
        raise AttributeError(name)

    def to_jwt(self):
        return "jwt"


class _FakeAudioSource:
    def __init__(self, *_args):
        self.capture_frame = AsyncMock()


def _install_fake_livekit(monkeypatch):
    rtc = types.SimpleNamespace(
        Room=_FakeRoom,
        RemoteAudioTrack=type("RemoteAudioTrack", (), {}),
        TrackSource=types.SimpleNamespace(SOURCE_MICROPHONE="mic"),
        ParticipantKind=types.SimpleNamespace(PARTICIPANT_KIND_SIP="sip"),
        AudioSource=_FakeAudioSource,
        LocalAudioTrack=types.SimpleNamespace(
            create_audio_track=lambda *_a, **_k: object()
        ),
        TrackPublishOptions=lambda **_k: object(),
        AudioFrame=lambda **_k: object(),
    )
    api = types.ModuleType("livekit.api")
    api.AccessToken = _FakeToken
    api.VideoGrants = lambda **_k: object()
    livekit = types.ModuleType("livekit")
    livekit.rtc = rtc
    livekit.api = api
    monkeypatch.setitem(sys.modules, "livekit", livekit)
    monkeypatch.setitem(sys.modules, "livekit.api", api)


@pytest.fixture
def fake_bridge_env(monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "wss://example.invalid")
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")
    _FakeRoom.instances = []
    _install_fake_livekit(monkeypatch)
    connectors = []

    def _factory(config):
        conn = _FakeConnector(config)
        connectors.append(conn)
        return conn

    monkeypatch.setattr(
        connector_module,
        "get_connector_registry",
        lambda: {"web_vapi": _factory},
    )
    return connectors


def test_bridge_stops_and_disconnects_at_max_duration(fake_bridge_env):
    connectors = fake_bridge_env
    bridge_input = RunBridgeInput(
        call_id="call-1",
        room_name="room-1",
        connection_type="web_vapi",
        customer_api_key="k",
        customer_assistant_id="a",
        max_duration_seconds=1,
    )

    async def _run():
        return await asyncio.wait_for(bridge.run_bridge(bridge_input), timeout=10)

    output = asyncio.run(_run())

    assert output.success is True
    assert output.room_name == "room-1"
    assert len(connectors) == 1
    connectors[0].disconnect.assert_awaited_once()
    assert len(_FakeRoom.instances) == 1
    _FakeRoom.instances[0].disconnect.assert_awaited_once()
