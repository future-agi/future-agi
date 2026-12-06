"""Open sockets close once the access token they were opened with is retired.

Sockets go through the production JWT middleware and URL router with real
access tokens, sent in the subprotocol offer as the browser does. Logout and
password reset go through the real HTTP views; only synthetic account setup
and direct token retirement use the ORM.
"""

import asyncio
import types
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async
from django.db import OperationalError
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts.authentication import decrypt_message, generate_encrypted_message
from accounts.models.auth_token import PASSWORD_RESET_PURPOSE, AuthToken, AuthTokenType
from accounts.services.token_service import issue_tokens
from sockets.membership import revalidate_user_sockets
from sockets.prompt_stream_consumer import PromptStreamConsumer
from sockets.saml_guard import SamlSocketGuard
from sockets.simulation_consumer import SimulationUpdateConsumer
from sockets.tests.test_membership_revalidation import (  # noqa: F401 - fixture
    APPLICATION,
    WebsocketCommunicator,
    api_client,
    broadcast,
    closed,
    create_member,
    create_organization,
    frames,
    open_direct_socket,
    outputs,
    process_channel_layer,
)
from tfc.middleware.jwt_auth import AUTH_PROTOCOL, JWTAuthMiddleware, _access_token_id

pytestmark = pytest.mark.django_db(transaction=True)

# The close code for a retired token; clients refresh and reconnect after it.
TOKEN_CLOSE_CODE = 4003
SAML_CLOSE_CODE = 4001
CONNECT = "/ws/connect/"
SIMULATION = "/ws/simulation-updates/"
PROMPT_STREAM = "/ws/prompt-stream/"
NEW_PASSWORD = "BrandNewSocketPass123!"


def access_token(user) -> str:
    return issue_tokens(user)["access"]


def offer(token: str) -> list[str]:
    return [AUTH_PROTOCOL, "bearer." + quote(token, safe="")]


def retire_tokens(user) -> None:
    """Retire every token of the user without notifying any socket."""

    assert AuthToken.objects.filter(user=user, is_active=True).update(is_active=False)


def retire_tokens_and_notify(user) -> None:
    retire_tokens(user)
    revalidate_user_sockets(user.pk)


def log_out(token: str) -> None:
    response = api_client().post(
        "/accounts/logout/", HTTP_AUTHORIZATION="Bearer " + token
    )
    assert response.status_code == 200, response.content


def reset_password(user) -> None:
    reset_row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    reset_token = generate_encrypted_message(
        {
            "user_id": str(user.pk),
            "id": str(reset_row.pk),
            "purpose": PASSWORD_RESET_PURPOSE,
        }
    )
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    response = api_client().post(
        f"/accounts/password-reset-confirm/{uidb64}/{reset_token}/",
        {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
        format="json",
    )
    assert response.status_code == 200, response.content


async def open_with_token(token: str, path: str, query: str):
    socket = WebsocketCommunicator(
        APPLICATION, f"{path}?{query}", subprotocols=offer(token)
    )
    assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
    return socket


async def open_connect_socket(token: str, org):
    socket = await open_with_token(token, CONNECT, f"organization_id={org.pk}")
    await socket.send_json_to({"type": "ping"})
    assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
    return socket


async def disconnect(*sockets):
    for socket in sockets:
        await socket.disconnect()


def test_logout_closes_only_the_sockets_of_that_session():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        token = await sync_to_async(access_token)(member)
        ended = await open_connect_socket(token, org)
        other = await open_connect_socket(
            await sync_to_async(access_token)(member), org
        )
        try:
            await sync_to_async(log_out)(token)
            events = await outputs(ended)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])

            # Another session of the same user keeps its socket.
            assert await other.receive_nothing(timeout=0.5)
            await other.send_json_to({"type": "ping"})
            assert await other.receive_json_from(timeout=10) == {"type": "pong"}
        finally:
            await disconnect(ended, other)

    asyncio.run(run())


def test_password_reset_closes_every_socket_of_the_user():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        sockets = [
            await open_connect_socket(await sync_to_async(access_token)(member), org),
            await open_connect_socket(await sync_to_async(access_token)(member), org),
            await open_with_token(
                await sync_to_async(access_token)(member),
                SIMULATION,
                f"test_id={uuid4()}&organization_id={org.pk}",
            ),
            await open_with_token(
                await sync_to_async(access_token)(member),
                PROMPT_STREAM,
                f"workspace_id={workspace.pk}",
            ),
        ]
        try:
            await sync_to_async(reset_password)(member)
            for socket in sockets:
                events = await outputs(socket, settle=0.5)
                assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await disconnect(*sockets)

    with patch.object(SimulationUpdateConsumer, "_subscribe_redis", AsyncMock()):
        asyncio.run(run())


def test_prompt_stream_frame_after_the_token_is_retired_starts_nothing():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        token = await sync_to_async(access_token)(member)
        socket = await open_with_token(
            token, PROMPT_STREAM, f"workspace_id={workspace.pk}"
        )
        try:
            await sync_to_async(retire_tokens)(member)
            await socket.send_json_to(
                {"type": "run_template", "template_id": "t", "version": "v1"}
            )
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await socket.disconnect()

    with patch.object(
        PromptStreamConsumer, "handle_run_template", new_callable=AsyncMock
    ) as handler:
        asyncio.run(run())
    handler.assert_not_awaited()


def test_idle_prompt_stream_closes_when_its_session_ends():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        token = await sync_to_async(access_token)(member)
        socket = await open_with_token(
            token, PROMPT_STREAM, f"workspace_id={workspace.pk}"
        )
        try:
            await sync_to_async(retire_tokens_and_notify)(member)
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await socket.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("interval", [0, 3600], ids=["elapsed", "recent"])
def test_push_rechecks_the_token_once_the_interval_has_passed(settings, interval):
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = interval
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        socket = await open_connect_socket(
            await sync_to_async(access_token)(member), org
        )
        try:
            await sync_to_async(retire_tokens)(member)
            message = {"marker": uuid4().hex}
            await broadcast(org, message)
            events = await outputs(socket, settle=0.5)
            if interval:
                # A recent check is reused for pushes; the next client frame
                # always checks again.
                assert (frames(events), closed(events)) == ([message], [])
                await socket.send_json_to({"type": "ping"})
                events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_token_check_never_extends_the_session():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    token = access_token(member)
    row = AuthToken.objects.get(id=decrypt_message(token)["id"])

    async def run():
        socket = await open_connect_socket(token, org)
        try:
            opened = await sync_to_async(
                lambda: AuthToken.objects.get(id=row.id).last_used_at
            )()
            for _ in range(3):
                await socket.send_json_to({"type": "ping"})
                assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
            after = await sync_to_async(
                lambda: AuthToken.objects.get(id=row.id).last_used_at
            )()
            assert after == opened
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_unavailable_token_check_keeps_the_socket_open(settings):
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 0
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        socket = await open_connect_socket(
            await sync_to_async(access_token)(member), org
        )
        try:
            # Retired, but the check cannot read that: nothing is refused.
            await sync_to_async(retire_tokens)(member)
            with patch.object(
                SamlSocketGuard,
                "_token_is_active",
                new_callable=AsyncMock,
                side_effect=OperationalError("synthetic database outage"),
            ) as check:
                message = {"marker": uuid4().hex}
                await broadcast(org, message)
                assert await socket.receive_json_from(timeout=10) == message
                await socket.send_json_to({"type": "ping"})
                assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
                assert check.await_count >= 2
            assert await socket.receive_nothing(timeout=0.5)
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_scope_without_a_token_id_is_not_checked(settings):
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 0
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        socket = await open_direct_socket(member, org, saml=False)
        try:
            await socket.send_json_to({"type": "ping"})
            assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
            message = {"marker": uuid4().hex}
            await broadcast(org, message)
            assert await socket.receive_json_from(timeout=10) == message
        finally:
            await socket.disconnect()

    with patch.object(
        SamlSocketGuard, "_token_is_active", new_callable=AsyncMock
    ) as check:
        asyncio.run(run())
    check.assert_not_awaited()


def token_consumer(**attributes):
    return types.SimpleNamespace(
        scope={
            "user": types.SimpleNamespace(id=uuid4()),
            "auth_scope": None,
            "auth_token_id": str(uuid4()),
        },
        close=AsyncMock(),
        **attributes,
    )


def test_retired_token_closes_with_the_reconnect_code_and_stops_work():
    consumer = token_consumer(_on_saml_revoked=AsyncMock())
    guard = SamlSocketGuard(consumer)

    with patch.object(
        SamlSocketGuard, "_token_is_active", new_callable=AsyncMock, return_value=False
    ):
        assert not asyncio.run(guard.ensure_live(inbound=False))
        # A closed socket is not checked or closed again.
        assert not asyncio.run(guard.ensure_live(inbound=True))

    consumer.close.assert_awaited_once_with(code=TOKEN_CLOSE_CODE)
    consumer._on_saml_revoked.assert_awaited_once()
    assert guard.revoked


def test_socket_closed_for_membership_is_not_closed_again():
    consumer = token_consumer(_membership=types.SimpleNamespace(closed=True))
    guard = SamlSocketGuard(consumer)

    with patch.object(
        SamlSocketGuard, "_token_is_active", new_callable=AsyncMock, return_value=False
    ) as check:
        assert not asyncio.run(guard.ensure_live(inbound=True))
        assert not asyncio.run(guard.ensure_token_live())

    check.assert_not_awaited()
    consumer.close.assert_not_awaited()


def test_forced_token_check_leaves_saml_sockets_to_their_own_checks():
    consumer = token_consumer()
    consumer.scope["auth_scope"] = types.SimpleNamespace(org_id=uuid4())
    guard = SamlSocketGuard(consumer)

    with (
        patch.object(SamlSocketGuard, "_validate", new_callable=AsyncMock) as saml,
        patch.object(
            SamlSocketGuard, "_token_is_active", new_callable=AsyncMock
        ) as token_check,
    ):
        assert asyncio.run(guard.ensure_token_live())

    saml.assert_not_awaited()
    token_check.assert_not_awaited()
    consumer.close.assert_not_awaited()


def test_refused_saml_credential_still_closes_with_4001():
    from accounts.saml_credential import SamlCredentialInvalid

    consumer = token_consumer()
    consumer.scope["auth_scope"] = types.SimpleNamespace(org_id=uuid4())
    guard = SamlSocketGuard(consumer)

    with patch.object(
        SamlSocketGuard,
        "_validate",
        new_callable=AsyncMock,
        side_effect=SamlCredentialInvalid("token_inactive"),
    ):
        assert not asyncio.run(guard.ensure_live(inbound=True))

    consumer.close.assert_awaited_once_with(code=SAML_CLOSE_CODE)


def test_handshake_names_the_access_row_of_a_non_saml_token():
    _, owner, _, _ = create_organization()
    token = access_token(owner)
    scopes = []

    async def consumer(scope, receive, send):
        scopes.append(scope)
        assert (await receive())["type"] == "websocket.connect"
        await send({"type": "websocket.accept"})

    async def run():
        socket = WebsocketCommunicator(
            JWTAuthMiddleware(consumer), CONNECT, subprotocols=offer(token)
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        await socket.wait()

    asyncio.run(run())
    assert scopes[0]["auth_scope"] is None
    assert scopes[0]["auth_token_id"] == str(decrypt_message(token)["id"])


def test_undecryptable_token_names_no_access_row():
    assert _access_token_id("synthetic-undecryptable-token") is None
