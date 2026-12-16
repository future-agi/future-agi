"""Socket handshakes separate refused credentials from unavailable authentication.

A refused credential closes with 4003, which the browser does not retry with
the same token. When the database or cache cannot be reached the credential
was never checked, so the handshake is refused before a socket is opened.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, quote

import pytest
from asgiref.testing import ApplicationCommunicator
from django.db import InterfaceError, OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.exceptions import AuthenticationFailed

from accounts.saml_credential import SamlCredentialInvalid
from tfc.middleware.jwt_auth import JWTAuthMiddleware

pytestmark = pytest.mark.django_db(transaction=True)

RETRYABLE = 1011
REFUSED = 4003


async def _inner(scope, receive, send):
    await send({"type": "websocket.accept"})


def handshake(query_string):
    token_values = parse_qs(query_string.decode("utf-8", errors="replace")).get("token")
    subprotocols = (
        ["fi.auth.v1", f"bearer.{quote(token_values[0], safe='')}"]
        if token_values and token_values[0]
        else []
    )

    async def run():
        app = ApplicationCommunicator(
            JWTAuthMiddleware(_inner),
            {
                "type": "websocket",
                "path": "/ws/connect/",
                "query_string": b"",
                "subprotocols": subprotocols,
            },
        )
        await app.send_input({"type": "websocket.connect"})
        events = [await app.receive_output(timeout=5)]
        if events[0]["type"] == "websocket.accept":
            if not await app.receive_nothing(timeout=0.2):
                events.append(await app.receive_output(timeout=5))
        await app.wait(timeout=5)
        return [
            (e["type"], e.get("code")) for e in events if e["type"] != "websocket.send"
        ]

    return asyncio.run(run())


@pytest.mark.parametrize(
    "failure",
    [
        OperationalError("synthetic database outage"),
        InterfaceError("synthetic closed connection"),
        RedisConnectionError("synthetic cache outage"),
    ],
    ids=["database", "connection", "cache"],
)
def test_unavailable_authentication_closes_with_a_retryable_code(failure):
    with patch("tfc.middleware.jwt_auth.decode_token", side_effect=failure):
        events = handshake(b"token=synthetic-token")
    assert events == [("websocket.close", RETRYABLE)]


def test_unreachable_database_closes_with_a_retryable_code():
    unreachable = MagicMock()
    unreachable.cursor.side_effect = OperationalError("synthetic database outage")
    with (
        patch("tfc.middleware.jwt_auth.connection", unreachable),
        patch("tfc.middleware.jwt_auth.decode_token") as decode,
    ):
        events = handshake(b"token=synthetic-token")
    decode.assert_not_called()
    assert events == [("websocket.close", RETRYABLE)]


@pytest.mark.parametrize(
    "refusal",
    [
        AuthenticationFailed("Invalid auth token"),
        SamlCredentialInvalid("token_inactive"),
    ],
    ids=["invalid-token", "saml-credential"],
)
def test_refused_credential_keeps_the_no_reconnect_code(refusal):
    with patch("tfc.middleware.jwt_auth.decode_token", side_effect=refusal):
        events = handshake(b"token=synthetic-token")
    assert events == [("websocket.accept", None), ("websocket.close", REFUSED)]


def test_missing_token_keeps_the_no_reconnect_code():
    with patch("tfc.middleware.jwt_auth.decode_token") as decode:
        events = handshake(b"")
    decode.assert_not_called()
    assert events == [("websocket.accept", None), ("websocket.close", REFUSED)]


def test_valid_token_reaches_the_consumer():
    user = MagicMock()
    with patch(
        "tfc.middleware.jwt_auth.decode_token",
        return_value=(user, "synthetic-token", None),
    ):
        events = handshake(b"token=synthetic-token")
    assert events == [("websocket.accept", None)]


async def _raise_before_accept(scope, receive, send):
    await receive()
    raise RuntimeError("synthetic failure")


async def _raise_after_accept(scope, receive, send):
    await receive()
    await send({"type": "websocket.accept"})
    raise RuntimeError("synthetic failure")


async def _raise_after_own_close(scope, receive, send):
    await receive()
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.close", "code": 4000})
    raise RuntimeError("synthetic failure")


def _guarded_events(inner, *, client_disconnects=False):
    """Run ``inner`` behind the middleware with a valid token.

    ``wait()`` re-raises an exception the middleware let escape, so finishing
    shows the error was handled.
    """

    async def run():
        app = ApplicationCommunicator(
            JWTAuthMiddleware(inner),
            {
                "type": "websocket",
                "path": "/ws/connect/",
                "query_string": b"",
                "subprotocols": ["fi.auth.v1", "bearer.synthetic-token"],
            },
        )
        await app.send_input({"type": "websocket.connect"})
        if client_disconnects:
            await app.send_input({"type": "websocket.disconnect", "code": 1001})
        events = []
        while not await app.receive_nothing(timeout=0.2):
            events.append(await app.receive_output(timeout=5))
        await app.wait(timeout=5)
        return [(e["type"], e.get("code")) for e in events]

    with patch(
        "tfc.middleware.jwt_auth.decode_token",
        return_value=(MagicMock(), "synthetic-token", None),
    ):
        return asyncio.run(run())


@pytest.mark.parametrize(
    "inner, expected",
    [
        (_raise_before_accept, [("websocket.close", RETRYABLE)]),
        (
            _raise_after_accept,
            [("websocket.accept", None), ("websocket.close", RETRYABLE)],
        ),
        # A close the application already sent is not followed by another.
        (
            _raise_after_own_close,
            [("websocket.accept", None), ("websocket.close", 4000)],
        ),
    ],
    ids=["before-accept", "after-accept", "after-own-close"],
)
def test_application_error_closes_instead_of_escaping(inner, expected):
    assert _guarded_events(inner) == expected


def test_application_error_after_client_disconnect_sends_nothing():
    async def inner(scope, receive, send):
        await receive()
        await send({"type": "websocket.accept"})
        await receive()
        raise RuntimeError("synthetic failure")

    events = _guarded_events(inner, client_disconnects=True)
    assert events == [("websocket.accept", None)]


def test_failing_send_does_not_escape():
    """The client is gone: the refusal and the fallback close both fail."""

    send = AsyncMock(side_effect=OSError("synthetic connection reset"))
    receive = AsyncMock(return_value={"type": "websocket.connect"})
    middleware = JWTAuthMiddleware(AsyncMock())
    scope = {"type": "websocket", "path": "/ws/connect/", "query_string": b""}

    asyncio.run(middleware(scope, receive, send))

    assert send.await_count == 2
    middleware.inner.assert_not_awaited()


@pytest.mark.parametrize("expiry", ["deactivated", "idle"])
def test_expired_access_token_keeps_the_no_reconnect_code(user, expiry):
    """A real expired access token, checked by the real decode_token, gets 4003."""
    from datetime import timedelta

    from django.utils import timezone

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import (
        AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
        AuthToken,
        AuthTokenType,
    )

    last_used_at = timezone.now()
    if expiry == "idle":
        last_used_at -= timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES + 5)
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=expiry != "deactivated",
        last_used_at=last_used_at,
    )
    token = generate_encrypted_message({"user_id": str(user.id), "id": str(row.id)})

    events = handshake(f"token={token}".encode())

    assert events == [("websocket.accept", None), ("websocket.close", REFUSED)]
