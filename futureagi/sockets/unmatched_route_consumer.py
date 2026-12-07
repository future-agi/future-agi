import structlog
from channels.generic.websocket import AsyncWebsocketConsumer

logger = structlog.get_logger(__name__)


class UnmatchedRouteConsumer(AsyncWebsocketConsumer):
    """Reject a WebSocket handshake for a path no route matches.

    Without a final route, the URL router raises for an unknown path; the
    exception reaches the ASGI server, which drops the connection in the
    middle of the handshake. Closing before acceptance rejects the handshake
    cleanly (HTTP 403) instead.
    """

    async def connect(self):
        logger.warning(
            "websocket_route_not_found",
            path=self.scope.get("path", ""),
        )
        await self.close()
