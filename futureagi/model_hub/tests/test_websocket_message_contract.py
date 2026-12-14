"""Exercise worker payloads through validation, routing and socket delivery."""

import asyncio
import errno
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import requests
from asgiref.sync import sync_to_async
from asgiref.testing import ApplicationCommunicator
from channels.layers import get_channel_layer
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate
from structlog.testing import capture_logs
from uvicorn.protocols.utils import ClientDisconnected

from accounts.models import Organization, OrgApiKey, User
from model_hub.utils import call_websocket
from sockets.consumer import DataConsumer
from sockets.targets import relay_delivery
from tfc.middleware.jwt_auth import JWTAuthMiddleware
from tfc.utils.websocket_relay_auth import (
    RELAY_SIGNATURE_HEADER,
    RELAY_TIMESTAMP_HEADER,
    relay_headers,
    relay_signature,
)
from tfc.views.socket import CallWebsocketView

ORG = "00000000-0000-4000-8000-000000000001"
OTHER_ORG = "00000000-0000-4000-8000-000000000002"
TARGET = "00000000-0000-4000-8000-000000000003"

# Wire shapes from usage_entries.WebSocketMessage, llm.py, prompt_generate.py
# and websocket_manager.py. Values are deliberately synthetic.
MESSAGES = [
    pytest.param(
        {
            "alert_title": "Evaluation limit reached",
            "alert_description": "Try again later",
            "subscription_title": "Usage allowance",
            "subscription_description": "Review your plan",
        },
        False,
        id="usage-rate-resource-and-credit-notification",
    ),
    pytest.param(
        {
            "type": "run_prompt",
            "uuid": TARGET,
            "chunk": "hello",
            "chunk_pos": "0",
            "streaming_status": "running",
            "current_activity": None,
        },
        True,
        id="llm-stream-chunk",
    ),
    pytest.param(
        {
            "type": "run_prompt",
            "template_id": TARGET,
            "session_uuid": TARGET,
            "version": "1",
            "streaming_status": "started",
            "output_format": {"type": "json", "fields": ["answer"]},
        },
        True,
        id="template-streaming",
    ),
    pytest.param(
        {
            "type": "billing_banner",
            "severity": "warning",
            "message": "Synthetic credit notice",
            "action": {"label": "Review usage", "url": "/usage"},
            "dismissible": True,
        },
        False,
        id="billing-banner",
    ),
]


@pytest.fixture(autouse=True)
def relay_settings():
    with override_settings(
        CLOUD_DEPLOYMENT="",
        WEBSOCKET_ENDPOINT="http://localhost:8000/call-websocket/",
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    ):
        yield


def signed_meta(organization_id, raw, *, now=None):
    """The relay headers for ``raw`` as request META entries."""

    return {
        "HTTP_" + name.upper().replace("-", "_"): value
        for name, value in relay_headers(organization_id, raw, now=now).items()
    }


def authenticate_relay(request, user: User, **auth_attributes):
    """Supply the request attributes normally set by API key authentication."""
    vars(request).update(auth_attributes)
    force_authenticate(request, user=user)


def post_relay(payload, *, raw=None, headers=None):
    """Call the relay as its internal caller: the system key and a signature."""

    raw = json.dumps(payload).encode() if raw is None else raw
    if headers is None:
        headers = relay_headers(ORG, raw)
    request = APIRequestFactory().post(
        "/call-websocket/",
        raw,
        content_type="application/json",
        **{
            "HTTP_" + name.upper().replace("-", "_"): value
            for name, value in headers.items()
        },
    )
    # The selected authenticated organization wins over both the user default
    # and any untrusted organization_id in the body.
    authenticate_relay(
        request,
        user=User(organization=Organization(id=OTHER_ORG)),
        organization=Organization(id=ORG),
        org_api_key=OrgApiKey(type="system", organization_id=ORG),
    )
    return CallWebsocketView.as_view()(request)


def relay_http(url, *, data, headers, **kwargs):
    # Forward the exact bytes and signature that call_websocket sent.
    response = post_relay(
        None,
        raw=data,
        headers={
            name: headers[name]
            for name in (RELAY_SIGNATURE_HEADER, RELAY_TIMESTAMP_HEADER)
            if name in headers
        },
    )
    response.render()
    http = requests.Response()
    http.status_code = response.status_code
    http._content = response.content
    return http


async def connect_socket(org_id):
    socket = ApplicationCommunicator(
        DataConsumer.as_asgi(),
        {
            "type": "websocket",
            "path": "/ws/connect/",
            "user": SimpleNamespace(id=org_id, organization_id=org_id),
        },
    )
    await socket.send_input({"type": "websocket.connect"})
    assert (await socket.receive_output())["type"] == "websocket.accept"
    return socket


async def receive_message(socket):
    event = await socket.receive_output()
    assert event["type"] == "websocket.send"
    return json.loads(event["text"])


async def resolve_org(scope, user):
    return user.organization_id


@contextmanager
def accessible_templates(*targets):
    """Treat ``targets`` as prompt templates the subscriber may read.

    A bare UUID subscription is authorized as a prompt template, on subscribe
    and on membership revalidation. These sockets use stub users with no
    template rows, so the lookup is stubbed; any other UUID is unknown.
    """

    allowed = {UUID(str(target)) for target in targets}

    def access(_user_id, _organization_id, template_id):
        return True if template_id in allowed else None

    lookup = AsyncMock(side_effect=access)
    with (
        patch("sockets.consumer.template_workspace_access", lookup),
        patch("sockets.membership.template_workspace_access", lookup),
    ):
        yield lookup


# Channels closes old DB connections in a worker thread before dispatch, even
# with mocked ORM lookups. Use transactional access for the real ASGI consumers.
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("message,targeted", MESSAGES)
def test_helper_messages_reach_only_authenticated_organization(message, targeted):
    assert_helper_delivery(message, targeted, TARGET)


def assert_helper_delivery(message, targeted, target):
    async def run():
        # No auth_scope: cover ordinary non-SAML sessions, not just scoped ones.
        own = await connect_socket(ORG)
        other = await connect_socket(OTHER_ORG)
        try:
            for socket in (own, other):
                await socket.send_input(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps({"type": "subscribe", "uuid": target}),
                    }
                )
                assert (await receive_message(socket))[
                    "type"
                ] == "subscription_confirmed"
            with (
                patch("model_hub.utils.OrgApiKey.no_workspace_objects") as keys,
                patch("model_hub.utils.requests.post", side_effect=relay_http) as post,
            ):
                keys.get.return_value = SimpleNamespace(
                    api_key="synthetic-key", secret_key="synthetic-secret"
                )
                result = await sync_to_async(call_websocket)(
                    ORG,
                    message,
                    send_to_uuid=targeted,
                    uuid=target if targeted else None,
                )
            assert result["status"] is True, result
            payload = json.loads(post.call_args.kwargs["data"])
            assert "organization_id" not in payload
            if not targeted:
                assert "uuid" not in payload
            assert await receive_message(own) == message
            assert await other.receive_nothing(timeout=0.1)
        finally:
            for socket in (own, other):
                await socket.send_input({"type": "websocket.disconnect", "code": 1000})
                await socket.wait()

    # Both organizations' sockets subscribe to a template target they may
    # read, so only the relay's organization scoping keeps them apart.
    with (
        patch("sockets.consumer.resolve_socket_organization", side_effect=resolve_org),
        accessible_templates(target),
    ):
        asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_unknown_uuid_target_is_denied():
    unknown = str(uuid4())

    async def run():
        socket = await connect_socket(ORG)
        try:
            await socket.send_input(
                {
                    "type": "websocket.receive",
                    "text": json.dumps({"type": "subscribe", "uuid": unknown}),
                }
            )
            assert await receive_message(socket) == {
                "type": "subscription_denied",
                "uuid": unknown,
                "reason": "unknown_target",
                "message": "Subscription unavailable",
            }
            # No group was joined: a stream for that UUID is not delivered.
            group, event = relay_delivery(ORG, {"marker": "synthetic"}, unknown)
            await get_channel_layer().group_send(group, event)
            assert await socket.receive_nothing(timeout=0.1)
        finally:
            await socket.send_input({"type": "websocket.disconnect", "code": 1000})
            await socket.wait()

    with (
        patch("sockets.consumer.resolve_socket_organization", side_effect=resolve_org),
        accessible_templates(TARGET) as lookup,
    ):
        asyncio.run(run())
    lookup.assert_awaited_once_with(ORG, ORG, UUID(unknown))


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"uuid": None},
        {"send_to_uuid": False, "uuid": None},
        {"send_to_uuid": False, "uuid": f"generate_{TARGET}"},
    ],
)
def test_broadcast_accepts_missing_null_and_unused_uuid(extra):
    async def run():
        layer = get_channel_layer()
        channel = await layer.new_channel()
        await layer.group_add(f"ws2.{ORG}", channel)
        message = {
            "alert_title": "Limit reached",
            "nested": {"items": [1, None, False]},
        }
        response = await sync_to_async(post_relay)(
            {"message": message, "organization_id": OTHER_ORG, **extra}
        )
        assert response.status_code == 200, response.data
        event = await asyncio.wait_for(layer.receive(channel), timeout=1)
        assert event == {
            "type": "send_data",
            "target": {"kind": "organization", "id": ORG},
            "data": message,
        }

    asyncio.run(run())


def test_structured_alert_text_is_normalized_before_delivery():
    with patch("tfc.views.socket.get_channel_layer") as layer:
        send = layer.return_value.group_send = AsyncMock()
        response = post_relay(
            {
                "message": {
                    "alert_title": {"label": "Synthetic"},
                    "alert_description": {"detail": "Synthetic"},
                }
            }
        )
    assert response.status_code == 200
    send.assert_awaited_once()
    assert send.await_args is not None
    assert send.await_args.args[1]["data"] == {
        "alert_title": "Notification",
        "alert_description": "",
    }


def test_legacy_text_is_enqueued_as_a_notification():
    with patch("tfc.views.socket.get_channel_layer") as layer:
        send = layer.return_value.group_send = AsyncMock()
        response = post_relay({"message": "Synthetic notice"})
    assert response.status_code == 200
    send.assert_awaited_once()
    assert send.await_args is not None
    assert send.await_args.args[1]["data"] == {"message": "Synthetic notice"}


@pytest.mark.parametrize("message", [None, [], [1], 1, True])
def test_non_object_non_string_messages_are_rejected(message):
    with patch("tfc.views.socket.get_channel_layer") as layer:
        response = post_relay({"message": message})
    assert response.status_code == 400
    layer.assert_not_called()


@pytest.mark.parametrize(
    "extra", [{}, {"uuid": None}, {"uuid": ""}, {"uuid": "not-a-uuid"}]
)
def test_targeted_delivery_requires_uuid(extra):
    with patch("tfc.views.socket.get_channel_layer") as layer:
        response = post_relay({"message": {}, "send_to_uuid": True, **extra})
    assert response.status_code == 400
    layer.assert_not_called()


@pytest.mark.parametrize("targeted", [False, True], ids=["room", "subscription"])
def test_new_relay_publishes_only_to_versioned_groups(targeted):
    group = f"ws2.{ORG}.{TARGET}" if targeted else f"ws2.{ORG}"
    with patch("tfc.views.socket.get_channel_layer") as layer:
        publish = layer.return_value.group_send = AsyncMock()
        response = post_relay(
            {
                "send_to_uuid": targeted,
                "uuid": TARGET,
                "message": {"session_uuid": TARGET},
            }
        )
    assert response.status_code == 200
    publish.assert_awaited_once_with(group, ANY)


@pytest.mark.parametrize("targeted", [False, True], ids=["room", "subscription"])
def test_relay_records_resolved_target_independently_of_message(targeted):
    message = {"uuid": OTHER_ORG}
    with patch("tfc.views.socket.get_channel_layer") as layer:
        publish = layer.return_value.group_send = AsyncMock()
        response = post_relay(
            {"send_to_uuid": targeted, "uuid": TARGET, "message": message}
        )
    assert response.status_code == 200
    target = (
        {"kind": "subscription", "id": TARGET}
        if targeted
        else {"kind": "organization", "id": ORG}
    )
    publish.assert_awaited_once_with(
        ANY, {"type": "send_data", "data": message, "target": target}
    )


def test_broadcast_uuid_is_application_data_not_a_subscription():
    consumer = synthetic_listener()
    message = {"uuid": TARGET}
    asyncio.run(
        consumer.send_data(
            {"target": {"kind": "organization", "id": ORG}, "data": message}
        )
    )
    consumer.send_json.assert_awaited_once_with(message)


def relay_on_socket(state, data, delivered):
    async def inner(scope, receive, send):
        assert (await receive())["type"] == "websocket.connect"
        if state != "unaccepted":
            await send({"type": "websocket.accept"})
        if state == "disconnected":
            assert (await receive())["type"] == "websocket.disconnect"
        elif state == "closed":
            await send({"type": "websocket.close"})

        async def deliver():
            consumer = synthetic_listener(transport=send)
            with capture_logs() as records:
                await consumer.send_data(
                    {"target": {"kind": "organization", "id": ORG}, "data": data}
                )
            delivered(records)

        if state == "receiving":
            await asyncio.gather(receive(), deliver())
        else:
            await deliver()

    return authenticated_socket(inner)


def authenticated_socket(inner):
    app = JWTAuthMiddleware(inner)
    app.get_user_from_token = AsyncMock(return_value=(object(), None, None))
    # Transport tests use synthetic authentication, including the DB-backed
    # support-session lookup. Real bearer classification is tested separately.
    app.is_support_bearer = AsyncMock(return_value=False)
    return app


@pytest.mark.parametrize(
    "state,failure,data,level",
    [
        ("disconnected", RuntimeError(), {}, "warning"),
        ("closed", RuntimeError(), {}, "warning"),
        ("open", RuntimeError(), {}, "error"),
        ("open", ClientDisconnected(), {}, "warning"),
        ("open", BrokenPipeError(), {}, "warning"),
        ("open", ConnectionResetError(), {}, "warning"),
        ("open", OSError(), {}, "error"),
        ("closed", OSError(errno.ENOBUFS, "buffer full"), {}, "error"),
        ("closed", TimeoutError(), {}, "error"),
        ("disconnected", RuntimeError("invalid frame"), {}, "error"),
        pytest.param(
            "open",
            RuntimeError("ASGI flow error: Transport not initialized or closed"),
            {},
            "warning",
            id="accepted-transport-closed",
        ),
        pytest.param(
            "open",
            RuntimeError("ASGI flow error: Transport closed"),
            {},
            "warning",
            id="accepted-granian-transport-closed",
        ),
        pytest.param(
            "unaccepted",
            RuntimeError("ASGI flow error: Transport closed"),
            {},
            "error",
            id="unaccepted-granian-transport-closed",
        ),
        pytest.param(
            "unaccepted",
            RuntimeError("ASGI flow error: Transport not initialized or closed"),
            {},
            "error",
            id="transport-not-initialized",
        ),
        pytest.param(
            "open",
            RuntimeError(
                "Unexpected ASGI message 'websocket.send', after sending "
                "'websocket.close' or response already completed."
            ),
            {},
            "warning",
            id="transport-reports-close",
        ),
        pytest.param(
            "closed",
            RuntimeError(
                "Unexpected ASGI message 'websocket.send', after sending "
                "'websocket.close'."
            ),
            {},
            "warning",
            id="send-after-close-frame",
        ),
        pytest.param("disconnected", None, object(), "error", id="encoding"),
    ],
)
def test_send_data_classifies_send_failure(state, failure, data, level):
    async def send(message):
        if message["type"] == "websocket.send" and failure is not None:
            raise failure

    receive = AsyncMock(
        side_effect=[{"type": "websocket.connect"}, {"type": "websocket.disconnect"}]
    )
    records = []
    app = relay_on_socket(state, data, records.extend)
    scope = {"path": "/ws/connect/", "subprotocols": ["fi.auth.v1", "bearer.synthetic"]}
    asyncio.run(app(scope, receive, send))
    assert receive.await_count == (2 if state == "disconnected" else 1)
    assert [record["log_level"] for record in records] == [level]
    if level == "warning":
        assert records[0]["event"] == "websocket_send_after_close"
        assert not records[0].get("exc_info")
    else:
        assert records[0]["event"] == "websocket_send_failed"
        assert records[0]["exc_info"] is True


@pytest.mark.parametrize(
    "next_frame,failure",
    [
        ("websocket.receive", RuntimeError("write failed")),
        ("websocket.disconnect", OSError(errno.ENOBUFS, "buffer full")),
    ],
    ids=["pending-data", "disconnect-after-enobufs"],
)
def test_send_data_preserves_pending_read_on_transport_error(next_frame, failure):
    async def run():
        read_started = asyncio.Event()
        release_read = asyncio.Event()
        received = []
        records = []

        async def receive():
            if not received:
                received.append("websocket.connect")
            else:
                read_started.set()
                await release_read.wait()
                received.append(next_frame)
            return {"type": received[-1]}

        async def send(message):
            if message["type"] == "websocket.send":
                await read_started.wait()
                if next_frame == "websocket.disconnect":
                    asyncio.get_running_loop().call_soon(release_read.set)
                raise failure

        def delivered(events):
            records.extend(events)
            if next_frame == "websocket.receive":
                release_read.set()

        app = relay_on_socket("receiving", {}, delivered)
        scope = {
            "path": "/ws/connect/",
            "subprotocols": ["fi.auth.v1", "bearer.synthetic"],
        }
        async with asyncio.timeout(5):
            await app(scope, receive, send)
        assert received == ["websocket.connect", next_frame]
        assert [record["event"] for record in records] == ["websocket_send_failed"]
        assert records[0]["log_level"] == "error"
        assert records[0]["exc_info"] is True

    asyncio.run(run())


def test_non_relay_frame_preserves_transport_exception():
    failure = ClientDisconnected("peer closed")
    caught = []

    async def inner(scope, receive, send):
        assert (await receive())["type"] == "websocket.connect"
        await send({"type": "websocket.accept"})
        assert (await receive())["type"] == "websocket.disconnect"
        with pytest.raises(ClientDisconnected) as error:
            await send({"type": "websocket.send", "text": "reply"})
        caught.append(error.value)

    async def send(message):
        if message["type"] == "websocket.send":
            raise failure

    scope = {
        "path": "/ws/prompt-stream/",
        "subprotocols": ["fi.auth.v1", "bearer.synthetic"],
    }
    receive = AsyncMock(
        side_effect=[{"type": "websocket.connect"}, {"type": "websocket.disconnect"}]
    )
    asyncio.run(authenticated_socket(inner)(scope, receive, send))
    assert caught == [failure]


@pytest.mark.parametrize("inbound_frame", [False, True], ids=["disconnect", "data"])
def test_send_data_after_granian_peer_disconnect(tmp_path, inbound_frame):
    from granian.constants import Interfaces
    from granian.server.embed import Server
    from websockets.asyncio.client import unix_connect

    async def run():
        delivered = asyncio.get_running_loop().create_future()
        relay = relay_on_socket("receiving", {}, delivered.set_result)
        writing = asyncio.Event()
        data_received = asyncio.Event()
        peer_closed = asyncio.Event()
        write_finished = asyncio.Event()
        failures = []

        async def app(scope, receive, send):
            async def receive_frame():
                message = await receive()
                if message["type"] == "websocket.receive":
                    data_received.set()
                elif message["type"] == "websocket.disconnect":
                    peer_closed.set()
                    await write_finished.wait()
                return message

            async def send_frame(message):
                if message["type"] == "websocket.send":
                    writing.set()
                    await peer_closed.wait()
                    try:
                        await send(message)
                    except (RuntimeError, OSError) as exc:
                        failures.append(repr(exc))
                        raise
                    finally:
                        write_finished.set()
                else:
                    await send(message)

            await relay(scope, receive_frame, send_frame)

        path = tmp_path / "relay.sock"
        # Keep the embedded server from replacing the test process's log handlers.
        with patch("granian.server.common.configure_logging"):
            server = Server(app, uds=path, interface=Interfaces.ASGINL)
        started = asyncio.Event()
        server.on_startup(started.set)
        task = asyncio.create_task(server.serve())

        async def connect():
            # The startup hook can run before the socket accepts connections,
            # so a refused or missing socket is retried within the timeout.
            while True:
                try:
                    return await unix_connect(
                        str(path),
                        uri="ws://localhost/ws/connect/",
                        subprotocols=["fi.auth.v1", "bearer.synthetic"],
                    )
                except (ConnectionRefusedError, FileNotFoundError):
                    await asyncio.sleep(0.05)

        try:
            async with asyncio.timeout(10):
                await started.wait()
                async with await connect() as client:
                    await writing.wait()
                    if inbound_frame:
                        # The only outstanding read gets data, not the disconnect.
                        await client.send("ping")
                        await data_received.wait()
                        client.transport.abort()
                        await client.wait_closed()
                        peer_closed.set()
                    else:
                        await client.close()
                return await delivered, failures
        finally:
            server.stop()
            await asyncio.wait_for(task, timeout=10)

    records, failures = asyncio.run(run())
    assert len(failures) == 1
    assert len(records) == 1, failures
    assert records[0]["event"] == "websocket_send_after_close", failures
    assert records[0]["log_level"] == "warning"
    assert not records[0].get("exc_info")


def synthetic_listener(*, transport=None):
    consumer = DataConsumer()
    consumer.organization_id = ORG
    consumer._guard = AsyncMock()
    consumer._membership = AsyncMock()
    consumer._pending_subscription_frames = []
    if transport is None:
        consumer.send_json = AsyncMock()
    else:
        consumer.base_send = transport
    return consumer


@pytest.mark.parametrize(
    "following", [OTHER_ORG, None], ids=["switched", "unsubscribed"]
)
def test_queued_chunk_only_reaches_current_subscription(following):
    consumer = synthetic_listener()
    event = {
        "target": {"kind": "subscription", "id": TARGET},
        "data": {"session_uuid": TARGET},
    }
    consumer.current_subscription = consumer._uuid_group_name(TARGET)
    asyncio.run(consumer.send_data(event))
    consumer.send_json.assert_awaited_once_with(event["data"])
    consumer.send_json.reset_mock()
    consumer.current_subscription = (
        consumer._uuid_group_name(following) if following else None
    )
    asyncio.run(consumer.send_data(event))
    consumer.send_json.assert_not_awaited()


@pytest.mark.parametrize(
    "target",
    [
        None,
        {},
        {"kind": "unknown", "id": TARGET},
        {"kind": "organization", "id": OTHER_ORG},
    ],
)
def test_unknown_or_unfollowed_target_is_not_a_broadcast(target):
    consumer = synthetic_listener()
    asyncio.run(consumer.send_data({"target": target, "data": {}}))
    consumer.send_json.assert_not_awaited()


@pytest.mark.parametrize("targeted", [False, True], ids=["room", "subscription"])
def test_in_process_publishers_use_the_same_routing_envelope(targeted):
    from model_hub.utils.utils import (
        send_message_to_channel_async,
        send_message_to_uuid_async,
    )

    message = {"marker": "synthetic"}
    with patch("model_hub.utils.utils.get_channel_layer") as layer:
        publish = layer.return_value.group_send = AsyncMock()
        if targeted:
            asyncio.run(send_message_to_uuid_async(TARGET, message, ORG))
            group, target = (
                f"ws2.{ORG}.{TARGET}",
                {"kind": "subscription", "id": TARGET},
            )
        else:
            asyncio.run(send_message_to_channel_async(ORG, message))
            group, target = f"ws2.{ORG}", {"kind": "organization", "id": ORG}
    publish.assert_awaited_once_with(
        group, {"type": "send_data", "data": message, "target": target}
    )


def test_relay_requires_authentication():
    request = APIRequestFactory().post(
        "/call-websocket/", {"message": {}}, format="json"
    )
    with patch("tfc.views.socket.get_channel_layer") as layer:
        response = CallWebsocketView.as_view()(request)
    assert response.status_code in (401, 403)
    layer.assert_not_called()


@pytest.mark.parametrize("targeted", [False, True])
@pytest.mark.parametrize("organization_attribute", ["missing", "none"])
def test_relay_requires_authenticated_organization(targeted, organization_attribute):
    raw = json.dumps(
        {
            "message": {"alert_title": "Synthetic notification"},
            "send_to_uuid": targeted,
            "uuid": TARGET,
            "organization_id": ORG,
        }
    ).encode()
    request = APIRequestFactory().post(
        "/call-websocket/",
        raw,
        content_type="application/json",
        **signed_meta(ORG, raw),
    )
    # Even a correctly signed system-key request needs its organization.
    # A legacy user FK and an untrusted body cannot restore tenant authority.
    authenticate_relay(
        request,
        user=User(organization=Organization(id=ORG)),
        org_api_key=OrgApiKey(type="system", organization_id=ORG),
        **({"organization": None} if organization_attribute == "none" else {}),
    )
    with patch("tfc.views.socket.get_channel_layer") as layer:
        layer.return_value.group_send = AsyncMock()
        response = CallWebsocketView.as_view()(request)
    assert response.status_code == 403
    assert response.data["code"] == "permission_denied"
    layer.assert_not_called()


@pytest.mark.parametrize(
    "key_type, key_org, signed_org, signed_body",
    [
        pytest.param("user", ORG, ORG, None, id="user-key"),
        pytest.param("mcp", ORG, ORG, None, id="mcp-key"),
        pytest.param(None, None, ORG, None, id="session-without-key"),
        pytest.param("system", OTHER_ORG, ORG, None, id="key-of-another-org"),
        pytest.param("system", ORG, OTHER_ORG, None, id="signed-for-another-org"),
        pytest.param("system", ORG, ORG, b"{}", id="signed-another-body"),
        pytest.param("system", ORG, None, None, id="unsigned"),
    ],
)
def test_relay_refuses_callers_other_than_the_internal_client(
    key_type, key_org, signed_org, signed_body
):
    raw = json.dumps({"message": {"alert_title": "Synthetic notification"}}).encode()
    headers = {}
    if signed_org is not None:
        headers.update(
            signed_meta(signed_org, raw if signed_body is None else signed_body)
        )
    request = APIRequestFactory().post(
        "/call-websocket/", raw, content_type="application/json", **headers
    )
    keys = (
        {"org_api_key": OrgApiKey(type=key_type, organization_id=key_org)}
        if key_type is not None
        else {}
    )
    authenticate_relay(request, user=User(), organization=Organization(id=ORG), **keys)
    with patch("tfc.views.socket.get_channel_layer") as layer:
        response = CallWebsocketView.as_view()(request)
    assert response.status_code == 403
    assert response.data["code"] == "permission_denied"
    layer.assert_not_called()


@pytest.mark.parametrize(
    "signature",
    [
        pytest.param("\u00e9" * 64, id="latin-1"),
        pytest.param("\u2603" + "0" * 63, id="non-latin"),
    ],
)
def test_relay_refuses_a_signature_with_non_ascii_characters(signature):
    raw = json.dumps({"message": {"alert_title": "Synthetic notification"}}).encode()
    with patch("tfc.views.socket.get_channel_layer") as layer:
        response = post_relay(
            None,
            raw=raw,
            headers={
                RELAY_SIGNATURE_HEADER: signature,
                RELAY_TIMESTAMP_HEADER: str(int(time.time())),
            },
        )
    assert response.status_code == 403
    assert response.data["code"] == "permission_denied"
    layer.assert_not_called()


def test_signature_check_treats_non_ascii_text_as_a_mismatch():
    from tfc.utils.websocket_relay_auth import relay_signature_is_valid

    raw = b"{}"
    now = 1_800_000_000
    valid = relay_signature(ORG, raw, now)
    signed_at = str(now)
    assert relay_signature_is_valid(ORG, raw, valid, signed_at, now=now)
    assert not relay_signature_is_valid(
        ORG, raw, valid[:-1] + "\u00e9", signed_at, now=now
    )
    assert not relay_signature_is_valid(
        ORG, raw, "\ud800" + valid[1:], signed_at, now=now
    )


@pytest.mark.parametrize(
    "signed_offset, timestamp",
    [
        pytest.param(-301, None, id="expired"),
        pytest.param(301, None, id="future-beyond-window"),
        pytest.param(0, "", id="missing"),
        pytest.param(0, "12.5", id="unparseable"),
        pytest.param(0, "-1", id="negative"),
    ],
)
def test_relay_refuses_a_signature_outside_its_time_window(signed_offset, timestamp):
    raw = json.dumps({"message": {"alert_title": "Synthetic notification"}}).encode()
    # A fixed clock, so the offset is exact however long signing takes.
    now = 1_800_000_000
    headers = relay_headers(ORG, raw, now=now + signed_offset)
    if timestamp is not None:
        headers[RELAY_TIMESTAMP_HEADER] = timestamp
    with (
        patch("tfc.utils.websocket_relay_auth.time.time", return_value=now),
        patch("tfc.views.socket.get_channel_layer") as layer,
    ):
        response = post_relay(None, raw=raw, headers=headers)
    assert response.status_code == 403
    layer.assert_not_called()


def test_captured_relay_request_is_refused_after_the_window():
    raw = json.dumps({"message": {"alert_title": "Synthetic notification"}}).encode()
    sent_at = 1_800_000_000
    headers = relay_headers(ORG, raw, now=sent_at)
    with patch("tfc.utils.websocket_relay_auth.time.time", return_value=sent_at + 5):
        assert post_relay(None, raw=raw, headers=headers).status_code == 200
    with (
        patch("tfc.utils.websocket_relay_auth.time.time", return_value=sent_at + 301),
        patch("tfc.views.socket.get_channel_layer") as layer,
    ):
        # The same bytes and headers, sent again later.
        assert post_relay(None, raw=raw, headers=headers).status_code == 403
    layer.assert_not_called()


@pytest.mark.parametrize("targeted", [False, True])
def test_enqueue_failure_is_not_reported_as_success(targeted):
    with (
        patch("tfc.views.socket.get_channel_layer") as layer,
        patch("tfc.views.socket.logger") as logger,
    ):
        layer.return_value.group_send = AsyncMock(
            side_effect=ConnectionError("private delivery detail")
        )
        response = post_relay({"message": {}, "send_to_uuid": targeted, "uuid": TARGET})
    assert response.status_code == 400
    logger.error.assert_called_once_with(
        "websocket_relay_delivery_failed",
        error_type="ConnectionError",
        exception_traceback=ANY,
    )
    assert "private delivery detail" not in str(response.data)


@pytest.mark.parametrize("failure", ["lookup", "create", "transport"])
def test_notification_failures_are_contained_and_sanitized(failure):
    with (
        patch("model_hub.utils.OrgApiKey.no_workspace_objects") as keys,
        patch("model_hub.utils.requests.post") as post,
        patch("model_hub.utils.logger") as logger,
    ):
        keys.get.return_value = SimpleNamespace(
            api_key="synthetic-key", secret_key="synthetic-secret"
        )
        if failure == "lookup":
            keys.get.side_effect = RuntimeError("private lookup detail")
        elif failure == "create":
            keys.get.side_effect = OrgApiKey.DoesNotExist
            keys.create.side_effect = RuntimeError("private creation detail")
        else:
            post.side_effect = requests.ConnectionError("private transport detail")
        result = call_websocket(ORG, {"alert_title": "Limit reached"})
    assert result["status"] == "error"
    logger.error.assert_called_once()
    assert "private" not in str(logger.error.call_args)
    assert "private" not in str(result)
    if failure != "transport":
        post.assert_not_called()


@override_settings(WEBSOCKET_ENDPOINT="http://[invalid")
def test_malformed_endpoint_is_a_contained_notification_failure():
    with (
        patch("model_hub.utils.OrgApiKey.no_workspace_objects") as keys,
        patch("model_hub.utils.logger") as logger,
    ):
        result = call_websocket(ORG, {})
    assert result["status"] == "error"
    keys.get.assert_not_called()
    logger.error.assert_called_once_with(
        "websocket_relay_failed",
        error_type="ValueError",
        exception_traceback=ANY,
        status_code=None,
        validation_fields=[],
    )


def test_http_validation_log_contains_only_status_and_known_field_names():
    response = requests.Response()
    response.status_code = 400
    response._content = json.dumps(
        {
            "result": {
                "uuid": ["private validation text"],
                "message": ["private message"],
                "private-field": ["secret"],
            }
        }
    ).encode()
    with (
        patch("model_hub.utils.OrgApiKey.no_workspace_objects") as keys,
        patch("model_hub.utils.requests.post", return_value=response),
        patch("model_hub.utils.logger") as logger,
    ):
        keys.get.return_value = SimpleNamespace(
            api_key="synthetic-key", secret_key="synthetic-secret"
        )
        result = call_websocket(ORG, {})
    assert result["status"] == "error"
    logger.error.assert_called_once_with(
        "websocket_relay_failed",
        error_type="HTTPError",
        exception_traceback=ANY,
        status_code=400,
        validation_fields=["message", "uuid"],
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "action,id_field,prefix,data",
    [
        (
            "generate_prompt",
            "generation_id",
            "generate_",
            {"statement": "Synthetic task"},
        ),
        (
            "improve_prompt",
            "improve_id",
            "improve_",
            {
                "existing_prompt": "Synthetic prompt",
                "improvement_requirements": "Be concise",
            },
        ),
    ],
)
@pytest.mark.parametrize("streaming", [False, True])
def test_relay_does_not_publish_structured_prompt_job_results(
    action, id_field, prefix, data, streaming
):
    from model_hub.views import prompt_template

    request = SimpleNamespace(
        data=data,
        headers={},
        workspace=None,
        user=SimpleNamespace(id=TARGET, organization=SimpleNamespace(id=ORG)),
    )
    # Exercise the real producer, replacing only billing/model work. The ID must
    # come from its response, not a test's approximation of the endpoint format.
    with (
        patch.object(prompt_template, "count_text_tokens", return_value=1),
        patch.object(prompt_template, "log_and_deduct_cost_for_api_request", None),
        patch.object(prompt_template, "PromptGenerator"),
        patch.object(prompt_template, "submit_with_retry") as submit,
        patch("tfc.ee_gating.check_ee_feature"),
    ):
        response = getattr(prompt_template.PromptTemplateViewSet(), action)(request)
    assert response.status_code == 200, response.data
    target = response.data["result"][id_field]
    assert target.startswith(prefix)
    assert submit.call_args.args[2][id_field] == target
    message = (
        {
            "type": id_field,
            "uuid": target,
            "chunk": "Synthetic chunk",
            "streaming_status": "running",
        }
        if streaming
        else {
            "type": action,
            id_field: target,
            "current_activity": "generate_initial_prompt",
            "status": "completed",
        }
    )
    assert_structured_job_rejected(target, message)


def assert_structured_job_rejected(target, message):
    with patch("tfc.views.socket.get_channel_layer") as layer:
        response = post_relay(
            {"message": message, "send_to_uuid": True, "uuid": target}
        )
    layer.assert_not_called()
    invalid = "Not a valid string."
    assert response.status_code == 400
    assert json.loads(response.render().content) == {
        "status": False,
        "type": "validation_error",
        "code": "invalid",
        "detail": invalid,
        "message": invalid,
        "error": invalid,
        "result": invalid,
        "details": {"message": [invalid]},
    }


@pytest.mark.parametrize("prefix", ["generate_", "improve_"])
def test_structured_job_target_returns_legacy_message_error(prefix):
    # Even a dict shaped like a normalized string is a structured wire value.
    assert_structured_job_rejected(prefix + TARGET, {"message": "Synthetic notice"})


@pytest.mark.parametrize(
    "target",
    [
        f"generate_{TARGET}",
        f"improve_{TARGET}",
        "generate_AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
        "improve_AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
    ],
)
def test_legacy_text_reaches_normalized_job_group(target):
    with patch("tfc.views.socket.get_channel_layer") as layer:
        publish = layer.return_value.group_send = AsyncMock()
        response = post_relay(
            {"message": "Synthetic notice", "send_to_uuid": True, "uuid": target}
        )
    assert response.status_code == 200
    publish.assert_awaited_once_with(
        f"ws2.{ORG}.{target.lower()}",
        {
            "type": "send_data",
            "target": {"kind": "subscription", "id": target.lower()},
            "data": {"message": "Synthetic notice"},
        },
    )


@pytest.mark.parametrize(
    "target",
    [
        "generate_",
        "improve_not-a-uuid",
        f"unknown_{TARGET}",
        f"generate_improve_{TARGET}",
        f"generate_{TARGET}extra",
        [TARGET],
        42,
    ],
)
def test_invalid_prefixed_targets_are_rejected(target):
    with patch("tfc.views.socket.get_channel_layer") as layer:
        response = post_relay({"message": {}, "send_to_uuid": True, "uuid": target})
    assert response.status_code == 400
    layer.assert_not_called()


def diagnostic_cause():
    # No exception text, source line, request object, or local value may be logged.
    sensitive = "synthetic-private-credential"
    raise ValueError(sensitive)


def diagnostic_origin(*args, **kwargs):
    try:
        diagnostic_cause()
    except ValueError as exc:
        raise ConnectionError("synthetic-private-payload") from exc


@pytest.mark.parametrize("boundary", ["lookup", "create", "transport", "delivery"])
def test_failure_logs_retain_origin_and_cause_without_sensitive_values(boundary):
    with (
        capture_logs() as events,
        patch("model_hub.utils.OrgApiKey.no_workspace_objects") as keys,
        patch("model_hub.utils.requests.post") as post,
        patch("tfc.views.socket.get_channel_layer") as layer,
    ):
        keys.get.return_value = SimpleNamespace(
            api_key="synthetic-key", secret_key="synthetic-secret"
        )
        if boundary == "lookup":
            keys.get.side_effect = diagnostic_origin
        elif boundary == "create":
            keys.get.side_effect = OrgApiKey.DoesNotExist
            keys.create.side_effect = diagnostic_origin
        elif boundary == "transport":
            post.side_effect = diagnostic_origin
        else:
            layer.return_value.group_send = AsyncMock(side_effect=diagnostic_origin)
        if boundary == "delivery":
            assert post_relay({"message": {}}).status_code == 400
        else:
            assert (
                call_websocket(ORG, {"sensitive": "synthetic-private-message"})[
                    "status"
                ]
                == "error"
            )
    event = next(
        event for event in events if event["event"].startswith("websocket_relay_")
    )
    assert event["log_level"] == "error"
    trace = event["exception_traceback"]
    assert trace[0]["error_type"] == "ConnectionError"
    assert trace[0]["chained_by"] == "cause"
    assert trace[1]["error_type"] == "ValueError"
    for entry, function in zip(
        trace[:2], ["diagnostic_origin", "diagnostic_cause"], strict=True
    ):
        origin = entry["frames"][-1]
        assert origin["function"] == function
        assert origin["file"] == "test_websocket_message_contract.py"
        assert origin["line"] > 0
    rendered = json.dumps(event)
    assert "synthetic-private" not in rendered
    assert "synthetic-secret" not in rendered
    assert "synthetic-key" not in rendered
    assert "exc_info" not in event
