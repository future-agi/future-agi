from urllib.parse import parse_qs, unquote

import structlog
from channels.db import database_sync_to_async
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection

from accounts.authentication import (
    INFRASTRUCTURE_ERRORS,
    bearer_is_support_session,
    decode_socket_token,
)
from accounts.services.credential_generation import CREDENTIAL_GENERATION_SCOPE_KEY
from sockets.exceptions import (
    WebsocketSendAfterClose,
    is_transport_disconnect,
    live_update_send,
)

logger = structlog.get_logger(__name__)

User = get_user_model()

# Close codes for a refused handshake. 4003 means the credential itself was
# refused, so the client must not retry it. 1011 means authentication could
# not be completed (database or cache unavailable); the client may retry.
INVALID_TOKEN_CLOSE_CODE = 4003
AUTH_UNAVAILABLE_CLOSE_CODE = 1011
# An unexpected server error; the client may retry with back-off.
UNEXPECTED_ERROR_CLOSE_CODE = 1011
_AUTH_UNAVAILABLE = object()

AUTH_PROTOCOL = "fi.auth.v1"
# Routes whose browser clients send the credential in the subprotocol offer.
# Matched exactly against the path with root_path removed; the query string is
# not part of the ASGI path, so query parameters such as test_id and
# workspace_id still reach the consumer unchanged.
AUTH_PATHS = {
    "/ws/connect/",
    "/ws/falcon-ai/",
    "/ws/prompt-stream/",
    "/ws/simulation-updates/",
}
# Emitted once per handshake that authenticates with ``?token=``. Carries the
# path only, never the token.
QUERY_TOKEN_AUTH_EVENT = "ws_query_token_auth"


class JWTAuthMiddleware:
    """Authenticate WebSocket connections before dispatching to a consumer."""

    def __init__(self, inner):
        self.inner = inner

    async def close_connection(self, send, code, reason):
        # A browser can only see our application-specific token rejection code
        # after acceptance. An unavailable auth check must not open a socket;
        # browsers surface that handshake failure as an ordinary network drop.
        if code == INVALID_TOKEN_CLOSE_CODE:
            await send({"type": "websocket.accept"})

        await send(
            {
                "type": "websocket.close",
                "code": code,
                "reason": reason,
            }
        )

    async def __call__(self, scope, receive, send):
        """Run the socket, closing it cleanly if anything below raises.

        An exception that leaves this application reaches the ASGI server,
        which drops the TCP connection without a close: in the middle of the
        handshake a proxy in front of it sees a partial response. That covers
        the URL router (for example a ``root_path`` the path does not start
        with), a consumer's channel-layer setup and polling, which run outside
        its message handlers, and this middleware's own sends. Log the error
        and close with 1011 instead; before acceptance that rejects the
        handshake (HTTP 403).
        """

        accepted = False
        closed = False

        async def tracked_send(message):
            nonlocal accepted, closed
            try:
                await send(message)
            except (RuntimeError, OSError) as exc:
                if (
                    live_update_send.get()
                    and message.get("type") == "websocket.send"
                    and is_transport_disconnect(exc, accepted=accepted, closed=closed)
                ):
                    raise WebsocketSendAfterClose from exc
                raise
            if message.get("type") == "websocket.accept":
                accepted = True
            elif message.get("type") == "websocket.close":
                closed = True

        async def tracked_receive():
            nonlocal closed
            message = await receive()
            if message.get("type") == "websocket.disconnect":
                closed = True
            return message

        try:
            return await self._authenticate_and_route(
                scope, tracked_receive, tracked_send
            )
        except Exception as exc:
            logger.exception(
                "websocket_application_error",
                error_type=type(exc).__name__,
            )
            if closed:
                return None
            try:
                await send(
                    {"type": "websocket.close", "code": UNEXPECTED_ERROR_CLOSE_CODE}
                )
            except Exception as close_exc:  # noqa: BLE001 - the client may be gone
                logger.warning(
                    "websocket_close_failed",
                    error_type=type(close_exc).__name__,
                )
            return None

    async def _authenticate_and_route(self, scope, receive, send):
        protocols = scope.get("subprotocols", [])
        remainder = scope["path"].removeprefix(scope.get("root_path", ""))
        path = "/" + remainder.lstrip("/")
        reply = send
        if path in AUTH_PATHS and AUTH_PROTOCOL in protocols:
            # Browsers require a selected protocol even to receive a 4003 close.
            async def select_protocol(message):
                if message["type"] == "websocket.accept":
                    message = {**message, "subprotocol": AUTH_PROTOCOL}
                await send(message)

            reply = select_protocol
            token = None
            if (
                len(protocols) == 2
                and protocols[0] == AUTH_PROTOCOL
                and protocols[1].startswith("bearer.")
            ):
                token = unquote(protocols[1].removeprefix("bearer."))
        else:
            # Older clients and routes not yet migrated use the original handshake.
            # Keep this fallback until QUERY_TOKEN_AUTH_EVENT stops appearing for
            # the migrated paths; removing it is a separate, later change.
            # A query string that is not UTF-8 must not raise here; its token
            # cannot be valid and is refused like any other.
            query = scope["query_string"].decode("utf-8", errors="replace")
            token = parse_qs(query).get("token", [""])[0]
            if token:
                logger.info(QUERY_TOKEN_AUTH_EVENT, path=path)

        if token:
            auth_result = await self.get_user_from_token(token)
            if auth_result is _AUTH_UNAVAILABLE:
                await self.close_connection(
                    reply,
                    AUTH_UNAVAILABLE_CLOSE_CODE,
                    "Authentication temporarily unavailable",
                )
                return
            if auth_result is None:
                await self.close_connection(
                    reply, INVALID_TOKEN_CLOSE_CODE, "Invalid token provided"
                )
                return
        else:
            await self.close_connection(
                reply, INVALID_TOKEN_CLOSE_CODE, "Invalid token provided"
            )
            return

        user, auth_scope, token_id, generation = auth_result
        # ``token`` is the bearer just accepted. An error here closes the
        # socket through the guard in ``__call__``.
        support_session = await self.is_support_bearer(user, token)
        scope["user"] = user
        scope["auth_scope"] = auth_scope
        # The socket carries the sign-in row it was opened with and the
        # user's credential generation. Its guard reads both again for every
        # frame and push, and closes the socket once either has ended.
        scope["auth_token_id"] = token_id
        scope[CREDENTIAL_GENERATION_SCOPE_KEY] = generation
        # Whether the bearer is a session support started for the user.
        scope["support_session"] = support_session
        return await self.inner(scope, receive, reply)

    @database_sync_to_async
    def is_support_bearer(self, user, bearer):
        try:
            close_old_connections()
            return bearer_is_support_session(user, bearer)
        finally:
            close_old_connections()

    @database_sync_to_async
    def get_user_from_token(self, token):
        """Validate the token; return ``(user, auth_scope, token_id, generation)``.

        Returns ``None`` when the credential is refused and ``_AUTH_UNAVAILABLE``
        when it could not be checked, for example while the database is down.
        """
        try:
            close_old_connections()
            with connection.cursor():
                try:
                    return decode_socket_token(token)
                except INFRASTRUCTURE_ERRORS as e:
                    logger.error(
                        "websocket_auth_unavailable",
                        error_type=type(e).__name__,
                    )
                    return _AUTH_UNAVAILABLE
                except Exception as e:
                    logger.warning(
                        "websocket_auth_failed",
                        error_type=type(e).__name__,
                    )
                    return None

        except Exception as e:
            # Opening the database connection failed; the token was never checked.
            logger.error(
                "websocket_auth_error",
                error_type=type(e).__name__,
            )
            return _AUTH_UNAVAILABLE
        finally:
            # Always ensure connections are closed
            close_old_connections()
