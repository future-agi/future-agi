"""Loopback signalling relay: the native LiveKit SDK must never follow a
customer server's redirect to another address."""

import asyncio

import aiohttp
import pytest
from aiohttp import web

from ee.voice.services.livekit.bridge.signal_relay import LiveKitSignalRelay
from simulate.services import livekit_url_policy as policy

pytestmark = pytest.mark.requires_ee


async def _start(app: web.Application) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    return runner, runner.addresses[0][1]


def _target(port: int) -> policy.LiveKitTarget:
    return policy.LiveKitTarget(
        http_base=f"http://127.0.0.1:{port}",
        ws_url=f"ws://127.0.0.1:{port}",
        scheme="ws",
        host="127.0.0.1",
        port=port,
        plain=True,
        addresses=("127.0.0.1",),
    )


def _session() -> aiohttp.ClientSession:
    # Same redirect refusal as create_livekit_aiohttp_session; the address
    # resolver is left out because these fixtures listen on loopback.
    return aiohttp.ClientSession(trace_configs=[policy.refuse_livekit_redirects()])


async def _redirecting_upstream(internal_hits: list[str]):
    internal = web.Application()

    async def _internal(request):
        internal_hits.append(request.path)
        return web.Response(text="internal")

    internal.router.add_route("*", "/{tail:.*}", _internal)
    internal_runner, internal_port = await _start(internal)

    upstream_paths: list[str] = []
    upstream = web.Application()

    async def _upstream(request):
        upstream_paths.append(request.path)
        raise web.HTTPFound(
            f"http://127.0.0.1:{internal_port}/internal-loopback{request.path}"
        )

    upstream.router.add_route("*", "/{tail:.*}", _upstream)
    upstream_runner, upstream_port = await _start(upstream)
    return internal_runner, upstream_runner, upstream_port, upstream_paths


def test_relay_never_hands_redirects_to_the_sdk():
    async def _run():
        internal_hits: list[str] = []
        (
            internal_runner,
            upstream_runner,
            port,
            upstream_paths,
        ) = await _redirecting_upstream(internal_hits)
        session = _session()
        relay = LiveKitSignalRelay(_target(port), session)
        relay_url = await relay.start()
        http_relay = relay_url.replace("ws://", "http://", 1)
        try:
            async with aiohttp.ClientSession() as client:
                with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                    await client.ws_connect(f"{relay_url}/rtc?access_token=t")
                assert exc_info.value.status == 502

                async with client.get(
                    f"{http_relay}/rtc/validate?access_token=t",
                    allow_redirects=False,
                ) as resp:
                    assert resp.status == 502
                    assert "Location" not in resp.headers
        finally:
            await relay.close()
            await session.close()
            await upstream_runner.cleanup()
            await internal_runner.cleanup()

        assert upstream_paths == ["/rtc", "/rtc/validate"]
        assert internal_hits == []

    asyncio.run(_run())


def test_relay_forwards_signal_frames_auth_header_and_query():
    async def _run():
        seen: dict = {}
        upstream = web.Application()

        async def _rtc(request):
            seen["auth"] = request.headers.get("Authorization")
            seen["query"] = dict(request.query)
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    await ws.send_bytes(b"echo:" + msg.data)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    await ws.send_str("echo:" + msg.data)
            return ws

        async def _validate(request):
            return web.Response(status=401, text="invalid token")

        upstream.router.add_get("/rtc", _rtc)
        upstream.router.add_get("/rtc/validate", _validate)
        upstream_runner, port = await _start(upstream)
        session = _session()
        relay = LiveKitSignalRelay(_target(port), session)
        relay_url = await relay.start()
        http_relay = relay_url.replace("ws://", "http://", 1)
        try:
            async with aiohttp.ClientSession() as client:
                ws = await client.ws_connect(
                    f"{relay_url}/rtc?protocol=15&sdk=python",
                    headers={"Authorization": "Bearer jwt-1"},
                )
                await ws.send_bytes(b"\x00\x01signal")
                msg = await asyncio.wait_for(ws.receive(), 5)
                assert msg.data == b"echo:\x00\x01signal"
                await ws.send_str("hello")
                msg = await asyncio.wait_for(ws.receive(), 5)
                assert msg.data == "echo:hello"
                await ws.close()

                async with client.get(f"{http_relay}/rtc/validate") as resp:
                    assert resp.status == 401
                    assert await resp.text() == "invalid token"

                async with client.get(f"{http_relay}/twirp/anything") as resp:
                    assert resp.status == 404
        finally:
            await relay.close()
            await session.close()
            await upstream_runner.cleanup()

        assert seen["auth"] == "Bearer jwt-1"
        assert seen["query"] == {"protocol": "15", "sdk": "python"}

    asyncio.run(_run())


def test_real_sdk_through_relay_does_not_reach_redirect_target():
    rtc = pytest.importorskip("livekit.rtc")

    async def _run():
        internal_hits: list[str] = []
        (
            internal_runner,
            upstream_runner,
            port,
            upstream_paths,
        ) = await _redirecting_upstream(internal_hits)
        session = _session()
        relay = LiveKitSignalRelay(_target(port), session)
        relay_url = await relay.start()
        room = rtc.Room()
        try:
            with pytest.raises(Exception):  # noqa: B017 - SDK error type varies
                await asyncio.wait_for(
                    room.connect(
                        relay_url,
                        "header.payload.sig",
                        rtc.RoomOptions(connect_timeout=5),
                    ),
                    60,
                )
        finally:
            await relay.close()
            await session.close()
            await upstream_runner.cleanup()
            await internal_runner.cleanup()

        assert "/rtc/validate" in upstream_paths
        assert internal_hits == []

    asyncio.run(_run())
