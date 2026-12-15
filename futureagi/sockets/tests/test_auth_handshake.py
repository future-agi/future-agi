from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import uuid4

import pytest

from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from tfc.middleware.jwt_auth import _AUTH_UNAVAILABLE, JWTAuthMiddleware

SUBPROTOCOL_PATHS = [
    "/ws/connect/",
    "/ws/falcon-ai/",
    "/ws/prompt-stream/",
    "/ws/simulation-updates/",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("root_path", ["", "/api", "/api/"])
@pytest.mark.parametrize("path", SUBPROTOCOL_PATHS)
async def test_new_and_legacy_handshakes_deliver_the_same_scope(
    path, root_path, settings, monkeypatch
):
    settings.WS_ALLOW_QUERY_TOKEN_AUTH = True
    user = object()
    identity = SimpleNamespace(token_id="id")
    scopes = []

    async def consumer(scope, receive, send):
        scopes.append(scope)
        assert (await receive())["type"] == "websocket.connect"
        await send({"type": "websocket.accept"})

    middleware = JWTAuthMiddleware(consumer)
    validate = AsyncMock(return_value=(user, identity, "padded=="))
    monkeypatch.setattr(middleware, "get_user_from_token", validate)
    # The support-session check reads the database, which this test does not use.
    support = AsyncMock(return_value=False)
    monkeypatch.setattr(middleware, "is_support_bearer", support)
    for protocols, query, selected in (
        ([], "workspace_id=w&token=padded%3D%3D", None),
        (["fi.auth.v1", "bearer.padded%3D%3D"], "workspace_id=w", "fi.auth.v1"),
    ):
        socket = WebsocketCommunicator(
            middleware, f"{root_path.rstrip('/')}{path}?{query}", subprotocols=protocols
        )
        socket.scope["root_path"] = root_path
        assert await socket.connect() == (True, selected)
        await socket.wait()
        validate.assert_awaited_once_with("padded==")
        validate.reset_mock()
        support.assert_awaited_once_with(user, "padded==")
        support.reset_mock()
        assert scopes[-1]["support_session"] is False
        assert scopes[-1]["user"] is user
        assert scopes[-1]["auth_scope"] is identity
        assert scopes[-1]["auth_token_id"] == "id"
        assert scopes[-1]["query_string"] == query.encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_path", ["", "/api/"])
@pytest.mark.parametrize("offer", [[], ["bearer.invalid"]], ids=["missing", "rejected"])
@pytest.mark.parametrize("path", SUBPROTOCOL_PATHS)
async def test_rejected_handshake_selects_the_protocol_then_closes(
    path, offer, root_path, settings, monkeypatch
):
    settings.WS_ALLOW_QUERY_TOKEN_AUTH = True
    inner = AsyncMock()
    middleware = JWTAuthMiddleware(inner)
    validate = AsyncMock(return_value=None)
    monkeypatch.setattr(middleware, "get_user_from_token", validate)
    socket = WebsocketCommunicator(
        middleware,
        f"{root_path.rstrip('/')}{path}?token=legacy",
        subprotocols=["fi.auth.v1", *offer],
    )
    socket.scope["root_path"] = root_path

    assert await socket.connect() == (True, "fi.auth.v1")
    closed = await socket.receive_output()
    assert closed["type"] == "websocket.close" and closed["code"] == 4003
    await socket.wait()
    inner.assert_not_awaited()
    if offer:
        validate.assert_awaited_once_with("invalid")
    else:
        validate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_result", "expected"),
    [(None, 4003), (_AUTH_UNAVAILABLE, 1011)],
    ids=["refused", "unavailable"],
)
async def test_subprotocol_auth_distinguishes_refused_and_unavailable(
    auth_result, expected
):
    send = AsyncMock()
    middleware = JWTAuthMiddleware(AsyncMock())
    middleware.get_user_from_token = AsyncMock(return_value=auth_result)
    scope = {
        "type": "websocket",
        "path": "/ws/connect/",
        "root_path": "",
        "query_string": b"",
        "subprotocols": ["fi.auth.v1", "bearer.token"],
    }

    await middleware(scope, AsyncMock(), send)

    messages = [call.args[0] for call in send.await_args_list]
    assert messages[-1] == {
        "type": "websocket.close",
        "code": expected,
        "reason": (
            "Invalid token provided"
            if expected == 4003
            else "Authentication temporarily unavailable"
        ),
    }
    message_types = [message["type"] for message in messages]
    if expected == 4003:
        assert message_types == ["websocket.accept", "websocket.close"]
    else:
        assert message_types == ["websocket.close"]


def uid_offer(user_id):
    """The optional third offer: the user id the browser tab shows."""

    return "uid." + quote(str(user_id), safe="")


async def connect_with_offer(protocols, user):
    """Open a socket whose token is valid and belongs to ``user``."""

    scopes = []

    async def consumer(scope, receive, send):
        scopes.append(scope)
        assert (await receive())["type"] == "websocket.connect"
        await send({"type": "websocket.accept"})

    middleware = JWTAuthMiddleware(consumer)
    validate = AsyncMock(return_value=(user, None, "token"))
    middleware.get_user_from_token = validate
    # The user's own sign-in; the support-session lookup reads the database.
    middleware.is_support_bearer = AsyncMock(return_value=False)
    socket = WebsocketCommunicator(middleware, "/ws/connect/", subprotocols=protocols)
    connected = await socket.connect()
    return socket, connected, scopes, validate


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "offered"),
    [
        (uuid4(), "same"),
        (uuid4(), "upper"),
        ("synthetic user+1@example.test", "same"),
        (uuid4(), None),
    ],
    ids=["matching", "matching-uppercase", "matching-encoded", "absent"],
)
async def test_matching_or_absent_user_id_offer_admits(user_id, offered):
    user = SimpleNamespace(id=user_id)
    protocols = ["fi.auth.v1", "bearer.token"]
    if offered == "same":
        protocols.append(uid_offer(user_id))
    elif offered == "upper":
        protocols.append(uid_offer(str(user_id).upper()))

    with patch("tfc.middleware.jwt_auth.logger") as logger:
        socket, connected, scopes, validate = await connect_with_offer(protocols, user)
        # Only the fixed protocol is selected, never the token or the id.
        assert connected == (True, "fi.auth.v1")
        await socket.wait()

    validate.assert_awaited_once_with("token")
    assert scopes[0]["user"] is user
    logged = repr(logger.mock_calls)
    assert str(user_id) not in logged
    assert quote(str(user_id), safe="") not in logged


@pytest.mark.asyncio
async def test_user_id_offer_for_another_account_closes_with_4001():
    user = SimpleNamespace(id=uuid4())
    shown = uuid4()

    with patch("tfc.middleware.jwt_auth.logger") as logger:
        socket, connected, scopes, validate = await connect_with_offer(
            ["fi.auth.v1", "bearer.token", uid_offer(shown)], user
        )
        # Accepted with the protocol selected, so the browser sees the code.
        assert connected == (True, "fi.auth.v1")
        closed = await socket.receive_output()
        await socket.wait()

    assert closed == {
        "type": "websocket.close",
        "code": 4001,
        "reason": "account_switched",
    }
    validate.assert_awaited_once_with("token")
    assert scopes == []
    # Neither user id reaches the logs.
    logged = repr(logger.mock_calls)
    assert str(shown) not in logged
    assert str(user.id) not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "protocols",
    [
        ["fi.auth.v1", "bearer.token", "user.synthetic"],
        ["fi.auth.v1", "bearer.token", "bearer.other"],
        ["fi.auth.v1", "bearer.token", "uid."],
        ["fi.auth.v1", "uid.synthetic", "bearer.token"],
        ["fi.auth.v1", "bearer.token", "uid.synthetic", "uid.synthetic"],
    ],
    ids=["wrong-prefix", "second-bearer", "empty-uid", "uid-first", "four-offers"],
)
async def test_malformed_user_id_offer_is_refused_like_a_malformed_offer(protocols):
    inner = AsyncMock()
    middleware = JWTAuthMiddleware(inner)
    validate = AsyncMock()
    middleware.get_user_from_token = validate
    socket = WebsocketCommunicator(middleware, "/ws/connect/", subprotocols=protocols)

    assert await socket.connect() == (True, "fi.auth.v1")
    closed = await socket.receive_output()
    assert closed["type"] == "websocket.close" and closed["code"] == 4003
    await socket.wait()
    inner.assert_not_awaited()
    validate.assert_not_awaited()
