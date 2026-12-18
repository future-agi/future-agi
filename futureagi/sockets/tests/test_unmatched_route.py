"""A WebSocket handshake that no route matches is rejected cleanly.

Without a final route the URL router raises for an unknown path, and the
exception reaches the ASGI server, which drops the connection in the middle
of the handshake. The JWT middleware turns an escaped error into a 1011
close, so the close code shows the catch-all route handled the path.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import sync_to_async
from channels.routing import URLRouter

from accounts.services.token_service import issue_tokens
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.routing import websocket_urlpatterns
from sockets.tests.test_membership_revalidation import create_organization
from sockets.unmatched_route_consumer import UnmatchedRouteConsumer
from tfc.middleware.jwt_auth import JWTAuthMiddleware

APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


@pytest.fixture(autouse=True)
def process_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


def test_unmatched_route_is_the_last_route():
    last = websocket_urlpatterns[-1]
    assert last.callback.consumer_class is UnmatchedRouteConsumer
    others = [route.callback.consumer_class for route in websocket_urlpatterns[:-1]]
    assert UnmatchedRouteConsumer not in others


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "path",
    [
        "/ws/no-such-route/",
        "/ws/graphs/",
        # The Falcon route requires the trailing slash the frontend sends.
        "/ws/falcon-ai",
        "/ws/falcon-ai/extra/",
    ],
)
def test_unmatched_path_rejects_the_handshake_cleanly(settings, path):
    settings.WS_ALLOW_QUERY_TOKEN_AUTH = True
    _, owner, _, _ = create_organization()

    async def run():
        token = await sync_to_async(lambda: issue_tokens(owner)["access"])()
        socket = WebsocketCommunicator(APPLICATION, f"{path}?token={token}")
        connected, code = await socket.connect(timeout=10)
        # The catch-all route refuses it; the middleware's 1011 fallback for
        # an escaped error is not involved.
        assert not connected
        assert code != 1011
        await socket.disconnect()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_non_utf8_query_string_is_refused_not_raised():
    inner = AsyncMock()
    middleware = JWTAuthMiddleware(inner)
    middleware.get_user_from_token = AsyncMock(return_value=None)
    socket = WebsocketCommunicator(middleware, "/ws/connect/")
    socket.scope["query_string"] = b"token=\xff\xfe"

    assert await socket.connect() == (True, None)
    closed = await socket.receive_output()
    assert closed["type"] == "websocket.close" and closed["code"] == 4003
    await socket.wait()
    inner.assert_not_awaited()
