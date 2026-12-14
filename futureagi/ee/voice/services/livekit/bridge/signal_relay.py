"""Loopback relay for LiveKit signalling traffic.

``rtc.Room.connect`` runs inside the native LiveKit SDK, which opens its own
HTTP connections. When the websocket upgrade fails it fetches
``/rtc/validate`` and follows any redirect the server returns, so a customer
LiveKit server could steer the voice worker to an internal address.

The relay listens on ``127.0.0.1`` and is the only URL the SDK is given. It
forwards ``/rtc*`` requests to the validated LiveKit target through the pinned
aiohttp session (address policy enforced at connect time, redirects refused,
proxy env vars ignored) and never hands a redirect back to the SDK.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import aiohttp
from aiohttp import WSMsgType, web

from simulate.services.livekit_url_policy import LiveKitTarget, LiveKitUrlRefused

logger = logging.getLogger(__name__)

_MAX_SIGNAL_MESSAGE_BYTES = 16 * 1024 * 1024
_MAX_VALIDATE_BODY_BYTES = 64 * 1024
_FORWARDED_HEADERS = ("Authorization", "User-Agent")


def _upstream_headers(request: web.Request) -> dict[str, str]:
    return {
        name: request.headers[name]
        for name in _FORWARDED_HEADERS
        if name in request.headers
    }


def _safe_status(status: int) -> int:
    """Map upstream statuses so the SDK never sees a redirect."""
    if 300 <= status < 400 or status < 100 or status > 599:
        return 502
    return status


async def _pipe(
    source: web.WebSocketResponse | aiohttp.ClientWebSocketResponse,
    sink: web.WebSocketResponse | aiohttp.ClientWebSocketResponse,
) -> None:
    async for msg in source:
        if msg.type == WSMsgType.BINARY:
            await sink.send_bytes(msg.data)
        elif msg.type == WSMsgType.TEXT:
            await sink.send_str(msg.data)
        else:
            break


class LiveKitSignalRelay:
    """Serve a loopback signalling endpoint that forwards to one LiveKit target."""

    def __init__(self, target: LiveKitTarget, session: aiohttp.ClientSession):
        self._target = target
        self._session = session
        self._runner: web.AppRunner | None = None
        self._sockets: set[web.WebSocketResponse] = set()
        self.url: str | None = None

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("GET", "/{tail:.*}", self._handle)
        runner = web.AppRunner(
            app,
            access_log=None,
            handle_signals=False,
            shutdown_timeout=5.0,
        )
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        port = runner.addresses[0][1]
        self.url = f"ws://127.0.0.1:{port}"
        return self.url

    async def close(self) -> None:
        runner = self._runner
        self._runner = None
        for ws in list(self._sockets):
            with contextlib.suppress(Exception):
                await ws.close()
        if runner is not None:
            await runner.cleanup()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        if not request.path.startswith("/rtc"):
            return web.Response(status=404)
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._relay_websocket(request)
        return await self._relay_get(request)

    async def _relay_get(self, request: web.Request) -> web.Response:
        url = f"{self._target.http_base}{request.rel_url}"
        try:
            async with self._session.get(
                url,
                headers=_upstream_headers(request),
                allow_redirects=False,
            ) as resp:
                body = await resp.content.read(_MAX_VALIDATE_BODY_BYTES)
                status = _safe_status(resp.status)
                if status != resp.status:
                    return web.Response(status=status)
                return web.Response(
                    status=status,
                    body=body,
                    content_type=resp.content_type or "text/plain",
                )
        except LiveKitUrlRefused:
            logger.warning("lk_signal_relay.get_refused")
            return web.Response(status=502)
        except Exception as e:  # noqa: BLE001 - never leak upstream details
            logger.warning("lk_signal_relay.get_failed error_type=%s", type(e).__name__)
            return web.Response(status=502)

    async def _relay_websocket(self, request: web.Request) -> web.StreamResponse:
        url = f"{self._target.ws_url}{request.rel_url}"
        try:
            upstream = await self._session.ws_connect(
                url,
                headers=_upstream_headers(request),
                max_msg_size=_MAX_SIGNAL_MESSAGE_BYTES,
            )
        except aiohttp.WSServerHandshakeError as e:
            logger.warning("lk_signal_relay.ws_handshake_failed status=%s", e.status)
            return web.Response(status=_safe_status(e.status))
        except LiveKitUrlRefused:
            logger.warning("lk_signal_relay.ws_refused")
            return web.Response(status=502)
        except Exception as e:  # noqa: BLE001 - never leak upstream details
            logger.warning("lk_signal_relay.ws_failed error_type=%s", type(e).__name__)
            return web.Response(status=502)

        downstream = web.WebSocketResponse(max_msg_size=_MAX_SIGNAL_MESSAGE_BYTES)
        self._sockets.add(downstream)
        try:
            await downstream.prepare(request)
            tasks = [
                asyncio.ensure_future(_pipe(downstream, upstream)),
                asyncio.ensure_future(_pipe(upstream, downstream)),
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with contextlib.suppress(BaseException):
                        await task
        finally:
            self._sockets.discard(downstream)
            with contextlib.suppress(Exception):
                await upstream.close()
            with contextlib.suppress(Exception):
                await downstream.close()
        return downstream
