"""WebSocket handshakes refuse access tokens carried in the URL query string."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, call, patch
from urllib.parse import quote

import pytest
from asgiref.testing import ApplicationCommunicator

from tfc.middleware.jwt_auth import (
    AUTH_PROTOCOL,
    INVALID_TOKEN_CLOSE_CODE,
    QUERY_TOKEN_REFUSED_EVENT,
    JWTAuthMiddleware,
)


async def _accept_inner(scope, receive, send):
    await send({"type": "websocket.accept"})


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    [
        "/ws/connect/",
        "/ws/falcon-ai/",
        "/ws/prompt-stream/",
        "/ws/simulation-updates/",
        "/ws/graphs/",
    ],
)
def test_query_token_is_refused_with_4003_and_logs_path_only(path):
    secret_token = "synthetic-query-secret-token-xyz"

    async def run():
        inner = AsyncMock(side_effect=_accept_inner)
        app = ApplicationCommunicator(
            JWTAuthMiddleware(inner),
            {
                "type": "websocket",
                "path": path,
                "query_string": f"token={quote(secret_token, safe='')}&workspace_id=ws-1".encode(),
            },
        )
        await app.send_input({"type": "websocket.connect"})
        events = [await app.receive_output(timeout=5)]
        if events[0]["type"] == "websocket.accept":
            events.append(await app.receive_output(timeout=5))
        await app.wait(timeout=5)
        return events, inner

    with (
        patch("tfc.middleware.jwt_auth.decode_token") as mock_decode,
        patch("tfc.middleware.jwt_auth.logger") as mock_logger,
    ):
        events, inner = asyncio.run(run())

    inner.assert_not_called()
    mock_decode.assert_not_called()
    assert [(e["type"], e.get("code")) for e in events] == [
        ("websocket.accept", None),
        ("websocket.close", INVALID_TOKEN_CLOSE_CODE),
    ]
    assert call(QUERY_TOKEN_REFUSED_EVENT, path=path) in mock_logger.warning.mock_calls
    logged = repr(mock_logger.mock_calls)
    assert secret_token not in logged
    assert quote(secret_token, safe="") not in logged


@pytest.mark.unit
def test_query_token_refused_even_when_subprotocol_also_offered():
    secret_token = "synthetic-both-query-and-subproto"

    async def run():
        inner = AsyncMock(side_effect=_accept_inner)
        app = ApplicationCommunicator(
            JWTAuthMiddleware(inner),
            {
                "type": "websocket",
                "path": "/ws/connect/",
                "query_string": f"token={quote(secret_token, safe='')}".encode(),
                "subprotocols": [
                    AUTH_PROTOCOL,
                    f"bearer.{quote(secret_token, safe='')}",
                ],
            },
        )
        await app.send_input({"type": "websocket.connect"})
        events = [await app.receive_output(timeout=5)]
        if events[0]["type"] == "websocket.accept":
            events.append(await app.receive_output(timeout=5))
        await app.wait(timeout=5)
        return events, inner

    with patch("tfc.middleware.jwt_auth.decode_token") as mock_decode:
        events, inner = asyncio.run(run())

    inner.assert_not_called()
    mock_decode.assert_not_called()
    assert [(e["type"], e.get("code")) for e in events] == [
        ("websocket.accept", None),
        ("websocket.close", INVALID_TOKEN_CLOSE_CODE),
    ]
