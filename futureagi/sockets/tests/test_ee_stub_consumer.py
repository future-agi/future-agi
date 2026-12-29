"""The upgrade-required stub ends cleanly whatever the client sends.

The consumer runs without the JWT middleware here, so an exception it raised
would be re-raised by ``disconnect()`` instead of being turned into a close.
"""

import asyncio

import pytest

from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.ee_stub_consumer import EEUpgradeConsumer


@pytest.fixture(autouse=True)
def process_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


# The consumer itself reads nothing, but Channels closes stale database
# connections around each handler, which pytest-django blocks without a mark.
# The sibling socket tests are marked the same way.
@pytest.mark.django_db(transaction=True)
def test_stub_closes_with_4402_and_ignores_later_frames():
    async def run():
        socket = WebsocketCommunicator(EEUpgradeConsumer.as_asgi(), "/ws/falcon-ai/")
        connected, _ = await socket.connect(timeout=10)
        assert connected
        frame = await socket.receive_json_from(timeout=10)
        assert frame["upgrade_required"] is True
        closed = await socket.receive_output(timeout=10)
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 4402

        # Frames the client sent before it read the close.
        await socket.send_to(text_data="not json")
        await socket.send_to(bytes_data=b"\x00\x01")
        await socket.send_json_to({"type": "ping"})
        assert await socket.receive_nothing(timeout=0.2)
        await socket.disconnect()

    asyncio.run(run())
