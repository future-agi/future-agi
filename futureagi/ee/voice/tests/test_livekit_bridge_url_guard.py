"""Voice bridge call-time LiveKit URL policy and SDK error sanitization."""

import asyncio
import importlib
import socket
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async

from ee.voice.services.livekit.bridge.connector import ConnectorConfig
from ee.voice.temporal.activities import bridge
from ee.voice.temporal.activities.voice_small import prepare_call
from simulate.services import livekit_url_policy as policy
from simulate.temporal.types.activities import PrepareCallInput, RunBridgeInput

pytestmark = pytest.mark.requires_ee


def _addrinfo(*ips: str) -> list[tuple]:
    entries = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
        entries.append((family, socket.SOCK_STREAM, 0, "", sockaddr))
    return entries


class _FakeToken:
    def __init__(self, *_args, **_kwargs):
        pass

    def __getattr__(self, name):
        if name.startswith("with_"):
            return lambda *_a, **_k: self
        raise AttributeError(name)

    def to_jwt(self):
        return "fake-jwt"


class _FakeAudioSource:
    def __init__(self, *_args):
        self.capture_frame = AsyncMock()


@pytest.fixture
def fake_livekit_runtime(monkeypatch):
    """Install fake livekit/livekit.api modules and reload livekit_connector."""
    state: dict = {
        "api_calls": [],
        "rooms": [],
        "create_room_error": None,
        "create_dispatch_error": None,
        "room_connect_error": None,
    }

    class _FakeLiveKitAPI:
        def __init__(self, *, url, api_key, api_secret, session=None):
            self.url = url
            self.api_key = api_key
            self.api_secret = api_secret
            self.session = session
            self.aclose = AsyncMock()

            async def _create_room(req):
                if state["create_room_error"] is not None:
                    raise state["create_room_error"]
                return req

            async def _create_dispatch(req):
                if state["create_dispatch_error"] is not None:
                    raise state["create_dispatch_error"]
                return types.SimpleNamespace(id="dispatch-1")

            self.room = types.SimpleNamespace(
                create_room=AsyncMock(side_effect=_create_room),
                delete_room=AsyncMock(),
            )
            self.agent_dispatch = types.SimpleNamespace(
                create_dispatch=AsyncMock(side_effect=_create_dispatch),
            )
            state["api_calls"].append(self)

    class _FakeRoom:
        def __init__(self):
            self.remote_participants = {}
            self.local_participant = types.SimpleNamespace(
                publish_track=AsyncMock(),
            )
            self.disconnect = AsyncMock()

            async def _connect(url, token):
                if state["room_connect_error"] is not None:
                    raise state["room_connect_error"]
                return None

            self.connect = AsyncMock(side_effect=_connect)
            state["rooms"].append(self)

        def on(self, _event):
            return lambda fn: fn

    rtc = types.SimpleNamespace(
        Room=_FakeRoom,
        Track=type("Track", (), {}),
        RemoteTrackPublication=type("RemoteTrackPublication", (), {}),
        RemoteParticipant=type("RemoteParticipant", (), {}),
        RemoteAudioTrack=type("RemoteAudioTrack", (), {}),
        TrackSource=types.SimpleNamespace(SOURCE_MICROPHONE="mic"),
        ParticipantKind=types.SimpleNamespace(PARTICIPANT_KIND_SIP="sip"),
        AudioSource=_FakeAudioSource,
        LocalAudioTrack=types.SimpleNamespace(
            create_audio_track=lambda *_a, **_k: object(),
        ),
        TrackPublishOptions=lambda **_k: object(),
        AudioFrame=lambda **_k: object(),
    )
    api = types.ModuleType("livekit.api")
    api.AccessToken = _FakeToken
    api.CreateAgentDispatchRequest = lambda **kw: kw
    api.CreateRoomRequest = lambda **kw: kw
    api.DeleteRoomRequest = lambda **kw: kw
    api.LiveKitAPI = _FakeLiveKitAPI
    api.VideoGrants = lambda **kw: kw

    livekit = types.ModuleType("livekit")
    livekit.rtc = rtc
    livekit.api = api

    monkeypatch.delitem(
        sys.modules,
        "ee.voice.services.livekit.bridge.livekit_connector",
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "livekit", livekit)
    monkeypatch.setitem(sys.modules, "livekit.api", api)

    connector_mod = importlib.import_module(
        "ee.voice.services.livekit.bridge.livekit_connector",
    )
    return connector_mod, state


@pytest.fixture
def make_livekit_bridge_call(db, organization, workspace, user):
    """Build a CallExecution whose stored AgentVersion uses livekit_bridge."""
    from model_hub.models.choices import (
        DatasetSourceChoices,
        SourceChoices,
        StatusType,
    )
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from simulate.models import AgentDefinition, AgentVersion, Scenarios
    from simulate.models.agent_definition import ProviderCredentials
    from simulate.models.run_test import RunTest
    from simulate.models.simulator_agent import SimulatorAgent
    from simulate.models.test_execution import CallExecution, TestExecution

    def _create(stored_url: str):
        agent = AgentDefinition.objects.create(
            agent_name="Stored LiveKit Bridge Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            provider="livekit_bridge",
            inbound=True,
            description="bridge agent",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            version_number=1,
            version_name="v1",
            configuration_snapshot={
                "provider": "livekit_bridge",
                "livekit_agent_name": "front-desk",
            },
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.LIVEKIT,
            api_key="lk-key-123",
            api_secret="lk-secret-456",
            server_url=stored_url,
            agent_name="front-desk",
        )
        sim = SimulatorAgent.objects.create(
            name="Bridge Sim",
            prompt="You are a simulator.",
            voice_provider="elevenlabs",
            voice_name="marissa",
            model="gpt-4",
            organization=organization,
            workspace=workspace,
        )
        dataset = Dataset.no_workspace_objects.create(
            name="Bridge DS",
            organization=organization,
            workspace=workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        col = Column.objects.create(
            dataset=dataset,
            name="situation",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        dataset.column_order = [str(col.id)]
        dataset.save()
        row = Row.objects.create(dataset=dataset, order=0)
        Cell.objects.create(dataset=dataset, column=col, row=row, value="hello")
        scn = Scenarios.objects.create(
            name="Bridge Scn",
            description="d",
            source="s",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            agent_definition=agent,
            status=StatusType.COMPLETED.value,
        )
        run_test = RunTest.objects.create(
            name="Bridge RT",
            description="d",
            agent_definition=agent,
            simulator_agent=sim,
            organization=organization,
            workspace=workspace,
        )
        te = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            total_scenarios=1,
            total_calls=1,
            simulator_agent=sim,
            agent_definition=agent,
        )
        return CallExecution.objects.create(
            test_execution=te,
            scenario=scn,
            agent_version=version,
            phone_number="+16505550100",
            status=CallExecution.CallStatus.PENDING,
            call_metadata={"call_direction": "inbound"},
        )

    return _create


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "stored_url",
    [
        "wss://127.0.0.1:7880",
        "wss://169.254.169.254",
        "wss://10.0.0.5:7880",
        "ws://legacy-public.livekit.example:7880",
        "wss://metadata.google.internal",
        "wss://public.livekit.example:6379",
        "wss://unresolvable.livekit.example",
        "",
    ],
)
async def test_prepare_call_refuses_stored_disallowed_livekit_url(
    make_livekit_bridge_call,
    workspace,
    monkeypatch,
    stored_url,
):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    call = await sync_to_async(make_livekit_bridge_call)(stored_url)

    with (
        patch("temporalio.activity.info"),
        patch.object(
            policy.socket,
            "getaddrinfo",
            side_effect=socket.gaierror("NXDOMAIN"),
        ),
    ):
        result = await prepare_call(
            PrepareCallInput(
                call_id=str(call.id),
                workspace_id=str(workspace.id),
            ),
        )

    assert result.error is not None
    assert "LiveKit URL" in result.error
    if stored_url:
        assert stored_url not in result.error


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("resolved_ip", ["127.0.0.1", "169.254.169.254", "10.0.0.5"])
async def test_prepare_call_refuses_stored_hostname_resolving_to_disallowed_ip(
    make_livekit_bridge_call,
    workspace,
    monkeypatch,
    resolved_ip,
):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    stored_url = "wss://internal-target.livekit.example"
    call = await sync_to_async(make_livekit_bridge_call)(stored_url)

    with (
        patch("temporalio.activity.info"),
        patch.object(
            policy.socket,
            "getaddrinfo",
            return_value=_addrinfo(resolved_ip),
        ),
    ):
        result = await prepare_call(
            PrepareCallInput(
                call_id=str(call.id),
                workspace_id=str(workspace.id),
            ),
        )

    assert result.error is not None
    assert "LiveKit URL" in result.error
    assert stored_url not in result.error
    assert resolved_ip not in result.error


@pytest.mark.django_db(transaction=True)
async def test_prepare_call_accepts_stored_public_livekit_url(
    make_livekit_bridge_call,
    fake_livekit_runtime,
    workspace,
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    call = await sync_to_async(make_livekit_bridge_call)(
        "wss://public.livekit.example",
    )

    with (
        patch("temporalio.activity.info"),
        patch.object(
            policy.socket,
            "getaddrinfo",
            return_value=_addrinfo("93.184.216.34"),
        ),
    ):
        result = await prepare_call(
            PrepareCallInput(
                call_id=str(call.id),
                workspace_id=str(workspace.id),
            ),
        )

    assert result.error is None
    assert result.connection_type == "web_livekit_bridge"
    assert result.metadata["customer_livekit_url"] == "wss://public.livekit.example"


def test_run_bridge_refuses_disallowed_livekit_url_before_joining_room(
    fake_livekit_runtime,
    monkeypatch,
):
    _, state = fake_livekit_runtime
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    monkeypatch.setenv("LIVEKIT_URL", "wss://our-livekit.example")
    monkeypatch.setenv("LIVEKIT_API_KEY", "our-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "our-secret")

    bridge_input = RunBridgeInput(
        call_id="call-disallowed",
        room_name="room-1",
        connection_type="web_livekit_bridge",
        customer_api_key="cust-key",
        customer_assistant_id="front-desk",
        max_duration_seconds=5,
        customer_livekit_url="wss://169.254.169.254",
        customer_livekit_api_key="cust-lk-key",
        customer_livekit_api_secret="cust-lk-secret",
    )

    with pytest.raises(policy.LiveKitUrlRefused):
        asyncio.run(bridge.run_bridge(bridge_input))

    assert state["rooms"] == []
    assert state["api_calls"] == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://127.0.0.1:7880",
        "wss://169.254.169.254",
        "wss://10.0.0.5:7880",
        "ws://public.livekit.example:7880",
        "wss://metadata.google.internal",
        "wss://public.livekit.example:6379",
    ],
)
def test_connector_refuses_disallowed_url_before_sdk_calls(
    fake_livekit_runtime,
    monkeypatch,
    bad_url,
):
    connector_mod, state = fake_livekit_runtime
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)

    conn = connector_mod.LiveKitBridgeConnector(
        ConnectorConfig(
            api_key="lk-key",
            assistant_id="front-desk",
            livekit_url=bad_url,
            livekit_api_secret="lk-secret",
            room_name="customer_room_1",
            call_id="call-1",
        )
    )

    with pytest.raises(policy.LiveKitUrlRefused):
        asyncio.run(conn.connect())

    assert state["api_calls"] == []
    assert state["rooms"] == []


def test_connector_uses_pinned_session_and_rechecks_before_room_connect(
    fake_livekit_runtime,
    monkeypatch,
):
    connector_mod, state = fake_livekit_runtime
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)

    fake_session = MagicMock()
    fake_session.close = AsyncMock()

    # First lookup (before LiveKitAPI) returns public IP; second lookup (before
    # rtc.Room.connect) rebinds to cloud metadata IP.
    with (
        patch.object(
            policy.socket,
            "getaddrinfo",
            side_effect=[
                _addrinfo("93.184.216.34"),
                _addrinfo("169.254.169.254"),
            ],
        ),
        patch.object(
            connector_mod,
            "create_livekit_aiohttp_session",
            return_value=fake_session,
        ) as session_factory,
    ):
        conn = connector_mod.LiveKitBridgeConnector(
            ConnectorConfig(
                api_key="lk-key",
                assistant_id="front-desk",
                livekit_url="wss://rebind.livekit.example:8443/ignored",
                livekit_api_secret="lk-secret",
                room_name="customer_room_rebind",
                call_id="call-rebind",
            )
        )
        with pytest.raises(policy.LiveKitUrlRefused):
            asyncio.run(conn.connect())

    session_factory.assert_called_once_with(allow_private=False, plain=False)
    assert len(state["api_calls"]) == 1
    assert state["api_calls"][0].url == "https://rebind.livekit.example:8443"
    assert state["api_calls"][0].session is fake_session
    state["api_calls"][0].aclose.assert_awaited_once()
    fake_session.close.assert_awaited_once()
    assert len(state["rooms"]) == 1
    state["rooms"][0].connect.assert_not_awaited()


def test_connector_connects_with_pinned_session_and_pins_private_ws(
    fake_livekit_runtime,
    monkeypatch,
):
    connector_mod, state = fake_livekit_runtime
    monkeypatch.setenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", "true")

    async def _run():
        with patch.object(
            policy.socket,
            "getaddrinfo",
            return_value=_addrinfo("10.20.30.40"),
        ):
            conn = connector_mod.LiveKitBridgeConnector(
                ConnectorConfig(
                    api_key="lk-key",
                    assistant_id="front-desk",
                    livekit_url="ws://private-lk.corp:7880",
                    livekit_api_secret="lk-secret",
                    room_name="customer_room_priv",
                    call_id="call-priv",
                )
            )
            await conn.connect()
            try:
                assert len(state["api_calls"]) == 1
                session = state["api_calls"][0].session
                assert session is not None
                assert session._trust_env is False
                assert isinstance(
                    session.connector._resolver,
                    policy.LiveKitAddressResolver,
                )
                assert len(session._trace_configs) == 1
                # The SDK only ever sees the loopback signalling relay; the
                # relay forwards to the pinned private address.
                relay = conn._signal_relay
                assert relay is not None
                assert relay._target.ws_url == "ws://10.20.30.40:7880"
                assert relay._session is session
                assert relay.url.startswith("ws://127.0.0.1:")
                state["rooms"][0].connect.assert_awaited_once_with(
                    relay.url,
                    "fake-jwt",
                )
            finally:
                await conn.disconnect()

    asyncio.run(_run())


@pytest.mark.parametrize(
    "error_slot",
    ["create_room_error", "create_dispatch_error", "room_connect_error"],
)
def test_connector_sdk_error_text_never_leaks_in_raised_exception(
    fake_livekit_runtime,
    monkeypatch,
    error_slot,
):
    connector_mod, state = fake_livekit_runtime
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    sentinel = "RAW-SDK-BANNER-SECRET-998877 internal_ip=10.9.8.7"
    state[error_slot] = ValueError(sentinel)
    target_url = "wss://secret-host.livekit.example"

    fake_session = MagicMock()
    fake_session.close = AsyncMock()

    with (
        patch.object(
            policy.socket,
            "getaddrinfo",
            return_value=_addrinfo("93.184.216.34"),
        ),
        patch.object(
            connector_mod,
            "create_livekit_aiohttp_session",
            return_value=fake_session,
        ),
    ):
        conn = connector_mod.LiveKitBridgeConnector(
            ConnectorConfig(
                api_key="lk-key",
                assistant_id="front-desk",
                livekit_url=target_url,
                livekit_api_secret="lk-secret",
                room_name="customer_room_err",
                call_id="call-err",
            )
        )
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(conn.connect())

    msg = str(exc_info.value)
    assert sentinel not in msg
    assert target_url not in msg
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    state["api_calls"][0].aclose.assert_awaited_once()
    fake_session.close.assert_awaited_once()


def test_connector_closes_signal_relay_when_room_connect_is_cancelled(
    fake_livekit_runtime,
    monkeypatch,
):
    connector_mod, state = fake_livekit_runtime
    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    state["room_connect_error"] = asyncio.CancelledError()

    fake_session = MagicMock()
    fake_session.close = AsyncMock()
    relays = []
    real_relay = connector_mod.LiveKitSignalRelay

    def _track_relay(*args, **kwargs):
        relay = real_relay(*args, **kwargs)
        relays.append(relay)
        return relay

    with (
        patch.object(
            policy.socket,
            "getaddrinfo",
            return_value=_addrinfo("93.184.216.34"),
        ),
        patch.object(
            connector_mod,
            "create_livekit_aiohttp_session",
            return_value=fake_session,
        ),
        patch.object(connector_mod, "LiveKitSignalRelay", side_effect=_track_relay),
    ):
        conn = connector_mod.LiveKitBridgeConnector(
            ConnectorConfig(
                api_key="lk-key",
                assistant_id="front-desk",
                livekit_url="wss://cancel.livekit.example",
                livekit_api_secret="lk-secret",
                room_name="customer_room_cancel",
                call_id="call-cancel",
            )
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(conn.connect())

    assert len(relays) == 1
    assert relays[0]._runner is None
    assert conn._signal_relay is None
    fake_session.close.assert_awaited_once()
