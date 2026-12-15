"""Falcon AI sockets end cleanly: no error escapes to the ASGI server.

An exception that escapes a consumer or the URL router reaches the ASGI
server, which drops the TCP connection mid-handshake or mid-stream instead of
answering. These tests drive the production JWT middleware and URL router
with real access tokens and check that each refusal or failure ends in an
explicit close with the expected code. The middleware closes with 1011 on any
error that would otherwise escape, so a completed ``disconnect()`` alone does
not show that the consumer handled an error itself: check the close code.
"""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from channels.exceptions import StopConsumer
from channels.routing import URLRouter
from django.db import OperationalError
from django.urls import re_path

from accounts.services.token_service import issue_tokens
from ee.falcon_ai import routing as falcon_routing
from ee.falcon_ai.consumers import (
    FEATURE_UNAVAILABLE_CLOSE_CODE,
    ORGANIZATION_SCOPE_CLOSE_CODE,
    UNEXPECTED_ERROR_CLOSE_CODE,
    FalconAIConsumer,
)
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.tests.test_membership_revalidation import create_organization
from sockets.unmatched_route_consumer import UnmatchedRouteConsumer
from tfc.capabilities.errors import CapabilityDenied
from tfc.ee_gating import FeatureUnavailable
from tfc.middleware.jwt_auth import JWTAuthMiddleware

# The production stack, with the Falcon route wired regardless of whether
# this environment enables the EE feature.
APPLICATION = JWTAuthMiddleware(
    URLRouter(
        [
            *falcon_routing.websocket_urlpatterns,
            re_path(r"^", UnmatchedRouteConsumer.as_asgi()),
        ]
    )
)


@pytest.fixture
def falcon_environment(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    with patch("ee.falcon_ai.consumers.check_ee_feature") as check_feature:
        yield check_feature


def access_token(user):
    return issue_tokens(user)["access"]


async def falcon_socket(user, query="", *, path="/ws/falcon-ai/", subprotocol=True):
    token = await sync_to_async(access_token)(user)
    if subprotocol:
        # The browser handshake: the token travels as a subprotocol offer.
        return WebsocketCommunicator(
            APPLICATION,
            f"{path}?{query}" if query else path,
            subprotocols=["fi.auth.v1", f"bearer.{quote(token, safe='')}"],
        )
    extra = f"&{query}" if query else ""
    return WebsocketCommunicator(APPLICATION, f"{path}?token={token}{extra}")


async def assert_usable(socket):
    await socket.send_json_to({"type": "ping"})
    assert await socket.receive_json_from(timeout=10) == {"type": "pong"}


# --- Connect -----------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("subprotocol", [False, True], ids=["legacy", "subprotocol"])
def test_valid_connection_is_accepted(settings, falcon_environment, subprotocol):
    if not subprotocol:
        settings.WS_ALLOW_QUERY_TOKEN_AUTH = True
    _, owner, workspace, _ = create_organization()

    async def run():
        socket = await falcon_socket(
            owner, f"workspace_id={workspace.pk}", subprotocol=subprotocol
        )
        connected, selected = await socket.connect(timeout=10)
        assert connected
        assert selected == ("fi.auth.v1" if subprotocol else None)
        try:
            await assert_usable(socket)
        finally:
            await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("workspace_id", ["not-a-uuid", "null", "undefined"])
def test_malformed_workspace_id_falls_back_instead_of_failing(
    falcon_environment, workspace_id
):
    # A malformed id used to raise ValidationError out of connect().
    _, owner, _, _ = create_organization()

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace_id}")
        connected, code = await socket.connect(timeout=10)
        assert connected, code
        try:
            await assert_usable(socket)
        finally:
            await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("key", ["currentWorkspaceId", "defaultWorkspaceId"])
def test_malformed_saved_workspace_falls_back_instead_of_failing(
    falcon_environment, key
):
    from accounts.models.user import User

    _, owner, _, _ = create_organization()
    User.objects.filter(pk=owner.pk).update(config={key: "not-a-uuid"})
    owner = User.objects.get(pk=owner.pk)

    async def run():
        socket = await falcon_socket(owner)
        connected, code = await socket.connect(timeout=10)
        assert connected, code
        try:
            await assert_usable(socket)
        finally:
            await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("subprotocol", [False, True], ids=["legacy", "subprotocol"])
def test_feature_unavailable_is_refused_with_a_visible_code(
    settings, falcon_environment, subprotocol
):
    if not subprotocol:
        settings.WS_ALLOW_QUERY_TOKEN_AUTH = True
    _, owner, workspace, _ = create_organization()
    falcon_environment.side_effect = FeatureUnavailable("falcon_ai")

    async def run():
        socket = await falcon_socket(
            owner, f"workspace_id={workspace.pk}", subprotocol=subprotocol
        )
        # Accepted only to deliver the code: a browser cannot read a code
        # sent before acceptance.
        connected, selected = await socket.connect(timeout=10)
        assert connected
        assert selected == ("fi.auth.v1" if subprotocol else None)
        closed = await socket.receive_output(timeout=10)
        assert closed["type"] == "websocket.close"
        assert closed["code"] == FEATURE_UNAVAILABLE_CLOSE_CODE
        # No frame precedes the close, and the application ends cleanly.
        assert await socket.receive_nothing(timeout=0.2)
        await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "denial",
    [
        # What the capability service raises when its resolver cannot answer.
        lambda: CapabilityDenied(
            feature_id="falcon_ai", reason_code="RESOLVER_UNAVAILABLE"
        ),
        # What the legacy entitlement path raises when its lookup fails.
        lambda: FeatureUnavailable(
            "falcon_ai", detail="Feature entitlement service is unavailable."
        ),
    ],
    ids=["resolver-unavailable", "legacy-lookup-failed"],
)
def test_entitlement_lookup_failure_closes_as_retryable_error(
    falcon_environment, denial
):
    """A lookup that could not answer is an outage, not a refusal.

    It must not send the terminal feature-unavailable code: the client stops
    reconnecting on that code, and the organization may well have the feature.
    """

    _, owner, workspace, _ = create_organization()
    falcon_environment.side_effect = denial()

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        connected, code = await socket.connect(timeout=10)
        assert (connected, code) == (False, UNEXPECTED_ERROR_CLOSE_CODE)
        await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_plan_denial_from_the_capability_service_is_still_a_refusal(
    falcon_environment,
):
    _, owner, workspace, _ = create_organization()
    falcon_environment.side_effect = CapabilityDenied(
        feature_id="falcon_ai", reason_code="PLAN_FEATURE_MISSING"
    )

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        connected, _ = await socket.connect(timeout=10)
        assert connected
        closed = await socket.receive_output(timeout=10)
        assert closed["code"] == FEATURE_UNAVAILABLE_CLOSE_CODE
        await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_frames_after_a_refusal_are_not_processed(falcon_environment):
    """A frame sent between the handshake and the refusal's close is dropped.

    The browser client sends ``reconnect`` as soon as the socket opens, and an
    organization that failed the entitlement check must not reach any handler.
    """

    _, owner, workspace, _ = create_organization()
    falcon_environment.side_effect = FeatureUnavailable("falcon_ai")

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        connected, _ = await socket.connect(timeout=10)
        assert connected
        closed = await socket.receive_output(timeout=10)
        assert closed["code"] == FEATURE_UNAVAILABLE_CLOSE_CODE

        await socket.send_json_to({"type": "ping"})
        await socket.send_json_to(
            {"type": "reconnect", "conversation_id": str(uuid.uuid4())}
        )
        await socket.send_json_to(
            {"type": "chat", "conversation_id": str(uuid.uuid4()), "message": "hi"}
        )
        await socket.send_to(text_data="not json")
        assert await socket.receive_nothing(timeout=0.2)
        await socket.disconnect()

    with (
        patch.object(FalconAIConsumer, "receive", new_callable=AsyncMock) as receive,
        patch.object(
            FalconAIConsumer, "receive_json", new_callable=AsyncMock
        ) as receive_json,
    ):
        asyncio.run(run())

    receive.assert_not_awaited()
    receive_json.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
def test_refusal_marks_the_socket_before_accepting():
    user = MagicMock(is_authenticated=True, id=uuid.uuid4())
    consumer = _bare_consumer({"type": "websocket", "query_string": b"", "user": user})
    marked = []
    consumer.accept = AsyncMock(side_effect=lambda: marked.append(consumer._refused))

    async_to_sync(consumer._refuse)(FEATURE_UNAVAILABLE_CLOSE_CODE, "synthetic")

    assert marked == [True]
    consumer.close.assert_awaited_once_with(code=FEATURE_UNAVAILABLE_CLOSE_CODE)


@pytest.mark.django_db(transaction=True)
def test_channel_layer_setup_failure_rejects_the_handshake_cleanly(
    falcon_environment,
):
    # new_channel() runs before any handler, outside the consumer's own guard.
    from tfc.channel_layers import ThreadSafeInMemoryChannelLayer

    _, owner, workspace, _ = create_organization()

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        connected, code = await socket.connect(timeout=10)
        assert (connected, code) == (False, UNEXPECTED_ERROR_CLOSE_CODE)
        await socket.disconnect()

    with patch.object(
        ThreadSafeInMemoryChannelLayer,
        "new_channel",
        new_callable=AsyncMock,
        side_effect=OperationalError("synthetic outage"),
    ):
        asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_channel_layer_receive_failure_closes_with_1011(falcon_environment):
    # The channel-layer poll also runs outside the consumer's own guard.
    from tfc.channel_layers import ThreadSafeInMemoryChannelLayer

    _, owner, workspace, _ = create_organization()

    async def run():
        fail = asyncio.Event()

        async def failing_receive(layer, channel):
            await fail.wait()
            raise OperationalError("synthetic outage")

        with patch.object(ThreadSafeInMemoryChannelLayer, "receive", failing_receive):
            socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
            connected, code = await socket.connect(timeout=10)
            assert connected, code
            await assert_usable(socket)
            fail.set()
            closed = await socket.receive_output(timeout=10)
            assert closed["type"] == "websocket.close"
            assert closed["code"] == UNEXPECTED_ERROR_CLOSE_CODE
            await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_root_path_outside_the_path_does_not_escape(falcon_environment):
    # The URL router refuses a path that does not start with root_path.
    _, owner, workspace, _ = create_organization()

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        socket.scope["root_path"] = "/synthetic-prefix"
        connected, _ = await socket.connect(timeout=10)
        assert not connected
        await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "failure",
    ["entitlement_check", "workspace_lookup", "group_add"],
)
def test_unexpected_connect_error_rejects_the_handshake_cleanly(
    falcon_environment, failure
):
    _, owner, workspace, _ = create_organization()
    outage = OperationalError("synthetic outage")
    patches = []
    if failure == "entitlement_check":
        falcon_environment.side_effect = outage
    elif failure == "workspace_lookup":
        patches.append(
            patch.object(
                FalconAIConsumer,
                "_get_workspace",
                new_callable=AsyncMock,
                side_effect=outage,
            )
        )
    else:
        from tfc.channel_layers import ThreadSafeInMemoryChannelLayer

        patches.append(
            patch.object(
                ThreadSafeInMemoryChannelLayer,
                "group_add",
                new_callable=AsyncMock,
                side_effect=outage,
            )
        )

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        # Before this change the error escaped and connect() re-raised it.
        connected, code = await socket.connect(timeout=10)
        assert (connected, code) == (False, UNEXPECTED_ERROR_CLOSE_CODE)
        await socket.disconnect()

    for active in patches:
        active.start()
    try:
        asyncio.run(run())
    finally:
        for active in patches:
            active.stop()


# --- Receive -----------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_malformed_frames_get_an_error_and_keep_the_socket(falcon_environment):
    _, owner, workspace, _ = create_organization()
    invalid = {"type": "error", "data": {"error": "Invalid message"}}

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        connected, code = await socket.connect(timeout=10)
        assert connected, code
        try:
            await socket.send_to(text_data="not json")
            assert await socket.receive_json_from(timeout=10) == invalid
            await socket.send_to(bytes_data=b"\x00\x01")
            assert await socket.receive_json_from(timeout=10) == invalid
            await socket.send_json_to(["not", "an", "object"])
            assert await socket.receive_json_from(timeout=10) == invalid

            await socket.send_json_to(
                {"type": "feedback", "message_id": "not-a-uuid", "feedback": "up"}
            )
            frame = await socket.receive_json_from(timeout=10)
            assert frame == {"type": "error", "data": {"error": "Message not found"}}

            await assert_usable(socket)

            await socket.send_json_to(
                {"type": "chat", "conversation_id": "not-a-uuid", "message": "hi"}
            )
            frame = await socket.receive_json_from(timeout=10)
            assert frame == {
                "type": "error",
                "data": {
                    "code": "workspace_unavailable",
                    "error": (
                        "The selected workspace is unavailable. "
                        "Select an accessible workspace and retry."
                    ),
                    "conversation_id": "not-a-uuid",
                    "client_message_id": None,
                },
            }
            assert await socket.receive_output(timeout=10) == {
                "type": "websocket.close",
                "code": 4003,
            }
        finally:
            await socket.disconnect()

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_unexpected_receive_error_closes_with_1011(falcon_environment):
    _, owner, workspace, _ = create_organization()

    async def run():
        socket = await falcon_socket(owner, f"workspace_id={workspace.pk}")
        connected, code = await socket.connect(timeout=10)
        assert connected, code
        with patch.object(
            FalconAIConsumer,
            "_owns_conversation",
            new_callable=AsyncMock,
            side_effect=OperationalError("synthetic outage"),
        ):
            await socket.send_json_to(
                {"type": "reconnect", "conversation_id": str(uuid.uuid4())}
            )
            closed = await socket.receive_output(timeout=10)
        assert closed["type"] == "websocket.close"
        assert closed["code"] == UNEXPECTED_ERROR_CLOSE_CODE
        await socket.disconnect()

    asyncio.run(run())


# --- Unit: paths not reachable with an ordinary token ------------------------


def _bare_consumer(scope):
    consumer = FalconAIConsumer()
    consumer.scope = scope
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    return consumer


@pytest.mark.django_db(transaction=True)
def test_organization_scope_mismatch_is_refused_with_a_visible_code():
    organization = MagicMock(id=uuid.uuid4())
    user = MagicMock(is_authenticated=True, id=uuid.uuid4())
    consumer = _bare_consumer(
        {
            "type": "websocket",
            "query_string": b"",
            "user": user,
            "auth_scope": SimpleNamespace(org_id=uuid.uuid4()),
        }
    )
    consumer._guard = MagicMock(ensure_live=AsyncMock(return_value=True))

    with patch.object(
        FalconAIConsumer,
        "_get_organization",
        new_callable=AsyncMock,
        return_value=organization,
    ):
        async_to_sync(consumer.connect)()

    consumer.accept.assert_awaited_once()
    consumer.close.assert_awaited_once_with(code=ORGANIZATION_SCOPE_CLOSE_CODE)
    consumer.send_json.assert_not_called()
    consumer.channel_layer.group_add.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_failed_group_discard_still_ends_the_consumer():
    consumer = _bare_consumer({"type": "websocket", "query_string": b""})
    consumer.user_group_name = "socket_user_synthetic"
    consumer.channel_layer.group_discard.side_effect = OperationalError("outage")

    async def run():
        with pytest.raises(StopConsumer):
            await consumer.dispatch({"type": "websocket.disconnect", "code": 1006})

    async_to_sync(run)()
