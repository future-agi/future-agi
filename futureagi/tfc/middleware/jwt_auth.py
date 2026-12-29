from datetime import timedelta
from typing import cast
from urllib.parse import parse_qs, unquote, urlencode

import structlog
from channels.db import database_sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.utils import timezone

from accounts.authentication import (
    INFRASTRUCTURE_ERRORS,
    bearer_is_support_session,
    decode_token,
    decrypt_message,
)
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.saml_credential import validate_saml_credential
from accounts.services.handoff_exchange import (
    KIND_WS,
    HandoffRefused,
    WebSocketPayload,
    redeem,
)
from sockets.exceptions import (
    WebsocketSendAfterClose,
    is_transport_disconnect,
    live_update_send,
)
from tfc.middleware.ws_session_guard import SessionGuard

logger = structlog.get_logger(__name__)

User = get_user_model()

# Close codes for a refused handshake. 4003 means the credential itself was
# refused, so the client must not retry it. 1011 means authentication could
# not be completed (database or cache unavailable); the client may retry.
INVALID_TOKEN_CLOSE_CODE = 4003
LIVE_RUN_INVALID_TOKEN_CLOSE_CODE = 4401
AUTH_UNAVAILABLE_CLOSE_CODE = 1011
# The token is valid but belongs to another user than the browser tab shows
# (another account signed in from a different tab). The browser client names
# the tab's account in every offer (authProtocols and openSocketWithToken in
# frontend/src/components/websocket/open-authenticated-socket.js), so this
# applies to every route in AUTH_PATHS. Clients do not reconnect.
ACCOUNT_SWITCHED_CLOSE_CODE = 4001
ACCOUNT_SWITCHED_REASON = "account_switched"
# An unexpected server error; the client may retry with back-off.
UNEXPECTED_ERROR_CLOSE_CODE = 1011
_AUTH_UNAVAILABLE = object()

AUTH_PROTOCOL = "fi.auth.v1"
BEARER_PREFIX = "bearer."
# Third offer: the user id the browser tab shows, percent-encoded. The browser
# client sends it on every socket that offers a token: a signed-in tab that
# does not know its account yet waits before opening one. The offer stays
# optional here for clients that do not send it. Sent in the offer rather than
# the query string, which is access-logged.
USER_ID_PREFIX = "uid."
# Response header advertised on GET /accounts/user-info/ so browser clients know
# this backend accepts the 3-entry [fi.auth.v1, bearer.<tok>, uid.<id>] offer.
WS_AUTH_UID_CAPABILITY_HEADER = "X-FI-WS-Auth-Uid"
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
LIVE_RUN_WS_PATH_PREFIX = "/ws/simulate/runs/"
# Emitted once per handshake that authenticates with ``?token=`` when legacy
# query-token auth is explicitly enabled. Carries the path only, never the token.
QUERY_TOKEN_AUTH_EVENT = "ws_query_token_auth"
# Emitted once per handshake refused for carrying ``?token=`` in the URL query
# string. Carries the path only, never the token.
QUERY_TOKEN_REFUSED_EVENT = "ws_query_token_refused"


def _allow_query_token_auth() -> bool:
    return bool(getattr(settings, "WS_ALLOW_QUERY_TOKEN_AUTH", False))


def _access_token_id(token: str) -> str | None:
    """Return the id of the access row behind an accepted token, or ``None``.

    Open sockets recheck that row, so a logout or password reset closes them.
    The token was already validated; this only reads its payload.
    """

    try:
        token_id = decrypt_message(token).get("id")
    except Exception:  # noqa: BLE001 - an unreadable payload names no row
        return None
    return str(token_id) if token_id else None


class JWTAuthMiddleware:
    """Authenticate WebSocket connections before dispatching to a consumer."""

    def __init__(self, inner):
        self.inner = inner

    async def close_connection(self, send, code, reason):
        # A browser can only see our application-specific close codes after
        # acceptance. An unavailable auth check must not open a socket;
        # browsers surface that handshake failure as an ordinary network drop.
        if code in (
            INVALID_TOKEN_CLOSE_CODE,
            LIVE_RUN_INVALID_TOKEN_CLOSE_CODE,
            ACCOUNT_SWITCHED_CLOSE_CODE,
        ):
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
        raw_query = scope.get("query_string", b"").decode("utf-8", errors="replace")
        query_params = parse_qs(raw_query, keep_blank_values=True, max_num_fields=16)
        ticket_values = query_params.get("ticket")
        if ticket_values is not None:
            if len(ticket_values) != 1 or not ticket_values[0]:
                await self.close_connection(
                    send, INVALID_TOKEN_CLOSE_CODE, "Invalid token provided"
                )
                return
            ticket_result = await self.get_user_from_ticket(ticket_values[0], path)
            if ticket_result is _AUTH_UNAVAILABLE:
                await self.close_connection(
                    send,
                    AUTH_UNAVAILABLE_CLOSE_CODE,
                    "Authentication temporarily unavailable",
                )
                return
            if ticket_result is None:
                await self.close_connection(
                    send, INVALID_TOKEN_CLOSE_CODE, "Invalid token provided"
                )
                return
            user, auth_scope, session_id, parameters, support_session = ticket_result
            scope["user"] = user
            scope["auth_scope"] = auth_scope
            scope["auth_token_id"] = session_id
            scope["support_session"] = support_session
            # Consumers keep their existing workspace/test query contract, but these
            # parameters came from the authenticated ticket POST, not the socket URL.
            scope["query_string"] = urlencode(parameters).encode("utf-8")
            user_id = getattr(user, "id", None)
            if session_id and user_id is not None:
                return await SessionGuard(session_id, user_id).run(
                    self.inner, scope, receive, send
                )
            return await self.inner(scope, receive, send)

        reply = send
        offered_user_id = None
        is_live_run_path = path.startswith(LIVE_RUN_WS_PATH_PREFIX)
        uses_subprotocol_auth = path in AUTH_PATHS or is_live_run_path
        # Live-run sockets close refused credentials with their own code.
        invalid_token_close_code = (
            LIVE_RUN_INVALID_TOKEN_CLOSE_CODE
            if is_live_run_path
            else INVALID_TOKEN_CLOSE_CODE
        )
        if uses_subprotocol_auth and AUTH_PROTOCOL in protocols:
            # Browsers require a selected protocol even to receive a 4003/4401 close.
            async def select_protocol(message):
                if message["type"] == "websocket.accept":
                    message = {**message, "subprotocol": AUTH_PROTOCOL}
                await send(message)

            reply = select_protocol

        if "token" in query_params and not _allow_query_token_auth():
            logger.warning(QUERY_TOKEN_REFUSED_EVENT, path=path)
            await self.close_connection(
                reply, invalid_token_close_code, "Invalid token provided"
            )
            return

        if uses_subprotocol_auth and AUTH_PROTOCOL in protocols:
            token = None
            # Exactly [fi.auth.v1, bearer.<token>] or, with the tab's user id,
            # [fi.auth.v1, bearer.<token>, uid.<id>]; anything else is refused.
            if (
                len(protocols) in (2, 3)
                and protocols[0] == AUTH_PROTOCOL
                and protocols[1].startswith(BEARER_PREFIX)
                and (len(protocols) == 2 or protocols[2].startswith(USER_ID_PREFIX))
            ):
                if len(protocols) == 3:
                    offered_user_id = unquote(protocols[2].removeprefix(USER_ID_PREFIX))
                # An empty user id offer is malformed, not absent.
                if offered_user_id != "":
                    token = unquote(protocols[1].removeprefix(BEARER_PREFIX))
        elif is_live_run_path:
            # Live-run sockets accept only fi.auth.v1 subprotocol credentials.
            token = None
        elif _allow_query_token_auth():
            # Explicit legacy opt-in for environments still transitioning off
            # query-string tokens. Refused by default above.
            query = scope["query_string"].decode("utf-8", errors="replace")
            token = parse_qs(query).get("token", [""])[0]
            if token:
                logger.info(QUERY_TOKEN_AUTH_EVENT, path=path)
        else:
            token = None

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
                    reply, invalid_token_close_code, "Invalid token provided"
                )
                return
        else:
            await self.close_connection(
                reply, invalid_token_close_code, "Invalid token provided"
            )
            return

        user, auth_scope, bearer = auth_result
        user_id = str(getattr(user, "id", ""))
        if offered_user_id is not None and offered_user_id.lower() != user_id.lower():
            # The shared token now belongs to an account another tab signed
            # in to. Logs carry the path only, never either user id.
            logger.info("websocket_account_switched", path=path)
            await self.close_connection(
                reply, ACCOUNT_SWITCHED_CLOSE_CODE, ACCOUNT_SWITCHED_REASON
            )
            return
        # An error here closes the socket through the guard in ``__call__``.
        support_session = await self.is_support_bearer(user, bearer)
        scope["user"] = user
        scope["auth_scope"] = auth_scope
        # A SAML scope carries its token id; any other sign-in has no auth
        # scope, so the id comes from the token itself.
        token_id = getattr(auth_scope, "token_id", None)
        scope["auth_token_id"] = token_id or _access_token_id(bearer)
        # Whether the bearer is a session support started for the user.
        scope["support_session"] = support_session
        session_id = scope["auth_token_id"]
        user_id = getattr(user, "id", None)
        if session_id and user_id is not None:
            return await SessionGuard(session_id, user_id).run(
                self.inner, scope, receive, reply
            )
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
        """Validate the token and return ``(user, auth_scope, token)``.

        Returns ``None`` when the credential is refused and ``_AUTH_UNAVAILABLE``
        when it could not be checked, for example while the database is down.
        """
        try:
            close_old_connections()
            with connection.cursor():
                try:
                    user, token, auth_scope = decode_token(token, transport="websocket")
                    return user, auth_scope, token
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

    @database_sync_to_async
    def get_user_from_ticket(self, ticket, path):
        """Redeem a one-time WebSocket handoff ticket bound to ``path``."""
        try:
            close_old_connections()
            payload = cast(WebSocketPayload, redeem(ticket, KIND_WS))
            if payload.get("path") != path:
                raise HandoffRefused()
            session_id = payload["session_id"]
            user_id = str(payload["user_id"])
            # Authoritative rows, not a token-cache hit: a ticket cannot revive a
            # revoked session or a deactivated user during its 60-second lifetime.
            row = (
                AuthToken.objects.filter(id=session_id)
                .values(
                    "id",
                    "user_id",
                    "auth_type",
                    "is_active",
                    "last_used_at",
                    "auth_origin",
                    "scoped_organization_id",
                    "origin_idp_id",
                    "origin_idp_generation",
                )
                .first()
            )
            now = timezone.now()
            threshold = now - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES)
            if (
                row is None
                or str(row["user_id"]) != user_id
                or row["auth_type"] != AuthTokenType.ACCESS.value
                or not row["is_active"]
                or row["last_used_at"] is None
                or row["last_used_at"] < threshold
            ):
                raise HandoffRefused()
            auth_scope = None
            if row["auth_origin"] == AuthTokenOrigin.SAML:
                auth_scope = validate_saml_credential(
                    dict(row), user_id, now=now, transport="websocket"
                )
            user = User.objects.select_related("organization").get(
                id=user_id, is_active=True
            )
            if (
                AuthToken.objects.filter(
                    id=session_id,
                    user_id=user_id,
                    user__is_active=True,
                    is_active=True,
                    auth_type=AuthTokenType.ACCESS.value,
                    last_used_at__gte=threshold,
                ).update(last_used_at=now)
                != 1
            ):
                raise HandoffRefused()
            support_session = row["auth_origin"] == SOS_ORIGIN
            return (
                user,
                auth_scope,
                session_id,
                payload.get("query") or {},
                support_session,
            )
        except INFRASTRUCTURE_ERRORS as exc:
            logger.error("websocket_auth_unavailable", error_type=type(exc).__name__)
            return _AUTH_UNAVAILABLE
        except Exception as exc:  # noqa: BLE001 - websocket auth boundary fails closed
            logger.warning("websocket_auth_failed", error_type=type(exc).__name__)
            return None
        finally:
            close_old_connections()
