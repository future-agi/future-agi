"""Open sockets end with the sessions they were opened in.

Sockets go through the production JWT middleware and URL router with real
access tokens, as in test_membership_revalidation.py, and sessions end through
the real HTTP views or management command. Every event that ends all of a
user's sessions advances the user's credential generation, and each open
socket of that user then closes with 4001, which clients do not reconnect
after. Ending one sign-in closes only the sockets opened with it, and other
users' sockets are never affected.
"""

import asyncio
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.core.management import call_command
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts.authentication import (
    decode_socket_token,
    decrypt_message,
    generate_encrypted_message,
)
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    PASSWORD_RESET_ORIGIN,
    PASSWORD_RESET_PURPOSE,
    AuthToken,
    AuthTokenType,
)
from accounts.services.credential_generation import (
    CREDENTIAL_GENERATION_SCOPE_KEY,
    advance_credential_generation,
    credential_generation,
)
from accounts.services.token_service import issue_tokens
from sockets import membership
from sockets.org_scope import organization_membership_is_active
from sockets.saml_guard import SIGN_IN_LAPSED_CLOSE_CODE, SamlSocketGuard
from sockets.tests.test_membership_revalidation import (  # noqa: F401 - fixture
    APPLICATION,
    SIGN_IN_ENDED_CLOSE_CODE,
    WebsocketCommunicator,
    add_membership,
    api_client,
    closed,
    create_member,
    create_organization,
    disconnect,
    frames,
    open_simulation_socket,
    open_socket,
    outputs,
    process_channel_layer,
    publish_simulation_update,
    relay,
    remove_member,
)
from tfc.channel_layers import ThreadSafeInMemoryChannelLayer
from tfc.middleware.jwt_auth import INVALID_TOKEN_CLOSE_CODE

pytestmark = pytest.mark.django_db(transaction=True)

# A prompt-stream frame that is answered with an error frame and nothing else.
PROBE = {"type": "synthetic_probe"}


def reset_password(user):
    """Set a new password through the view an emailed reset link opens."""

    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        auth_origin=PASSWORD_RESET_ORIGIN,
        is_active=True,
        last_used_at=timezone.now(),
    )
    token = generate_encrypted_message(
        {"id": str(row.pk), "user_id": str(user.pk), "purpose": PASSWORD_RESET_PURPOSE}
    )
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    password = "Synthetic-New-Password-82!"
    response = api_client().post(
        f"/accounts/password-reset-confirm/{uid}/{token}/",
        {"new_password": password, "repeat_password": password},
        format="json",
    )
    assert response.status_code == 200, response.content


def sign_out(access):
    """Sign out through the endpoint with the ``access`` bearer."""

    response = api_client().post(
        "/accounts/logout/", format="json", HTTP_AUTHORIZATION=f"Bearer {access}"
    )
    assert response.status_code == 200, response.content


def lapse(access):
    """Leave ``access`` unused for longer than HTTP lets an access row idle."""

    idle = timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES + 1)
    AuthToken.objects.filter(id=decrypt_message(access)["id"]).update(
        last_used_at=timezone.now() - idle
    )


def end_sessions(event, owner, member, org):
    """Run one event that ends every session of ``member``."""

    if event == "password-reset":
        reset_password(member)
    elif event == "reset-command":
        call_command(
            "reset_password",
            email=member.email,
            password="Synthetic-Command-Password-82!",
            stdout=StringIO(),
        )
    elif event == "member-removal":
        remove_member(owner, member)
    elif event == "account-deactivation":
        assert member.deactivate_account(org.pk)
    else:
        raise AssertionError(f"unknown event {event}")


async def open_prompt_socket(user, workspace):
    token = await sync_to_async(lambda: issue_tokens(user)["access"])()
    socket = WebsocketCommunicator(
        APPLICATION, f"/ws/prompt-stream/?token={token}&workspace_id={workspace.pk}"
    )
    connected, code = await socket.connect(timeout=10)
    assert connected, code
    await assert_probe_answered(socket)
    return socket


async def assert_probe_answered(socket):
    """Send the probe; the open socket answers it with its error frame."""

    await socket.send_json_to(PROBE)
    answer = await socket.receive_json_from(timeout=10)
    assert answer["type"] == "error"
    assert answer["message"] == f"Unknown message type: {PROBE['type']}"


class JoinGate:
    """Make one socket of ``user`` wait just before it joins the user's group.

    What runs while the socket waits there commits before the socket can hear
    its notice, as when a session ends during the handshake.
    """

    def __init__(self, user):
        self._group = membership.user_socket_group(user.pk)
        self._armed = True
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    def installed(self):
        join = ThreadSafeInMemoryChannelLayer.group_add

        async def group_add(layer, group, channel):
            if self._armed and group == self._group:
                self._armed = False
                self.reached.set()
                await self.release.wait()
            return await join(layer, group, channel)

        return patch.object(ThreadSafeInMemoryChannelLayer, "group_add", group_add)


async def connect_through_gate(gate, path, application=APPLICATION):
    """Send the handshake and return once the socket waits at ``gate``."""

    socket = WebsocketCommunicator(application, path)
    await socket.send_input({"type": "websocket.connect"})
    await asyncio.wait_for(gate.reached.wait(), timeout=10)
    return socket


def kinds(events):
    """Each ASGI event as ``(type, close code)``; only a close has a code."""

    return [(event["type"], event.get("code")) for event in events]


def socket_path(route, token, org, workspace):
    """The production path of ``route``, opened with ``token``."""

    if route == "relay":
        return f"/ws/connect/?token={token}&organization_id={org.pk}"
    if route == "prompt-stream":
        return f"/ws/prompt-stream/?token={token}&workspace_id={workspace.pk}"
    return (
        f"/ws/simulation-updates/?token={token}&test_id={uuid4()}"
        f"&organization_id={org.pk}"
    )


@pytest.mark.parametrize(
    "event",
    ["password-reset", "reset-command", "member-removal", "account-deactivation"],
)
def test_each_session_ending_event_closes_open_sockets(event):
    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        # A prompt-stream socket follows no membership, so only the ended
        # sign-in can close it.
        socket = await open_prompt_socket(member, workspace)
        control = await open_prompt_socket(owner, workspace)
        try:
            await sync_to_async(end_sessions)(event, owner, member, org)
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [SIGN_IN_ENDED_CLOSE_CODE])
            # Another user's socket is unaffected.
            await assert_probe_answered(control)
        finally:
            await disconnect(socket, control)

    asyncio.run(run())
    assert credential_generation(member.pk) == 1
    assert credential_generation(owner.pk) == 0


def test_removal_through_the_endpoint_closes_relay_sockets_of_other_memberships():
    org, owner, workspace, _ = create_organization()
    elsewhere, elsewhere_owner, elsewhere_workspace, key = create_organization()
    member = create_member(org, workspace)
    add_membership(member, elsewhere, elsewhere_workspace)

    async def run():
        # This socket follows the membership that stays active.
        socket = await open_socket(member, elsewhere)
        control = await open_socket(elsewhere_owner, elsewhere)
        try:
            await sync_to_async(remove_member)(owner, member)
            message = await sync_to_async(relay)(key)
            assert await control.receive_json_from(timeout=10) == message
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [SIGN_IN_ENDED_CLOSE_CODE])
        finally:
            await disconnect(socket, control)

    asyncio.run(run())
    assert organization_membership_is_active(member.pk, elsewhere.pk)


@pytest.mark.parametrize("route", ["relay", "prompt-stream"])
def test_inbound_frame_after_sessions_end_is_refused_and_closes(monkeypatch, route):
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    # Even if the notice sent after commit never arrives, the next frame from
    # the client reads the sign-in again.
    monkeypatch.setattr("sockets.membership._notify_user_sockets", lambda *_: None)

    async def run():
        if route == "relay":
            socket, frame = await open_socket(member, org), {"type": "ping"}
        else:
            socket, frame = await open_prompt_socket(member, workspace), PROBE
        try:
            await sync_to_async(reset_password)(member)
            assert await socket.receive_nothing(timeout=0.5)
            await socket.send_json_to(frame)
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [SIGN_IN_ENDED_CLOSE_CODE])
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_an_advanced_generation_alone_closes_every_socket_of_the_user():
    org, owner, workspace, key = create_organization()
    member = create_member(org, workspace)

    async def run():
        relay_socket = await open_socket(member, org)
        prompt_socket = await open_prompt_socket(member, workspace)
        control = await open_socket(owner, org)
        try:
            # The sign-in rows stay active; only the generation moves on.
            await sync_to_async(advance_credential_generation)(member.pk)
            for socket in (relay_socket, prompt_socket):
                events = await outputs(socket)
                assert (frames(events), closed(events)) == (
                    [],
                    [SIGN_IN_ENDED_CLOSE_CODE],
                )
            message = await sync_to_async(relay)(key)
            assert await control.receive_json_from(timeout=10) == message
        finally:
            await disconnect(relay_socket, prompt_socket, control)

    asyncio.run(run())
    assert credential_generation(member.pk) == 1


def test_signing_out_closes_only_the_sockets_of_that_sign_in():
    org, _, workspace, key = create_organization()
    member = create_member(org, workspace)
    signed_out = issue_tokens(member)["access"]

    async def run():
        socket = await open_socket(member, org, token=signed_out)
        other = await open_socket(member, org)
        try:
            await sync_to_async(sign_out)(signed_out)
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [SIGN_IN_ENDED_CLOSE_CODE])
            # The member's other sign-in, and its socket, stay open.
            message = await sync_to_async(relay)(key)
            assert await other.receive_json_from(timeout=10) == message
        finally:
            await disconnect(socket, other)

    asyncio.run(run())
    # One sign-in ended; the account's sessions as a whole did not.
    assert credential_generation(member.pk) == 0


def test_a_socket_whose_sign_in_lapsed_unused_closes_so_the_client_reconnects():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    token = issue_tokens(member)["access"]

    async def run():
        socket = await open_socket(member, org, token=token)
        try:
            await sync_to_async(lapse)(token)
            # The next frame reads the sign-in and finds it unused too long.
            await socket.send_json_to({"type": "ping"})
            events = await outputs(socket)
            assert frames(events) == []
            assert closed(events) == [SIGN_IN_LAPSED_CLOSE_CODE]
        finally:
            await disconnect(socket)

    asyncio.run(run())
    # The code a handshake with that bearer gets: the client takes a new
    # access bearer and connects again, which it does not do after 4001.
    assert SIGN_IN_LAPSED_CLOSE_CODE == INVALID_TOKEN_CLOSE_CODE
    assert SIGN_IN_LAPSED_CLOSE_CODE != SIGN_IN_ENDED_CLOSE_CODE


def test_pushes_reuse_a_recent_sign_in_read_until_a_notice(
    settings, django_assert_num_queries
):
    # Long enough that the pushes below all fall inside one window.
    settings.SOCKET_SIGN_IN_REUSE_SECONDS = 60
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    _, auth_scope, token_id, generation = decode_socket_token(
        issue_tokens(member)["access"]
    )
    consumer = SimpleNamespace(
        scope={
            "user": member,
            "auth_scope": auth_scope,
            "auth_token_id": token_id,
            CREDENTIAL_GENERATION_SCOPE_KEY: generation,
        },
        accept=AsyncMock(),
        close=AsyncMock(),
    )
    guard = SamlSocketGuard(consumer)

    async def pushes(count):
        return [await guard.ensure_live(inbound=False) for _ in range(count)]

    # A stream of pushes or chunks reads the sign-in once.
    with django_assert_num_queries(1):
        assert async_to_sync(pushes)(50) == [True] * 50
    # An inbound frame always reads it.
    with django_assert_num_queries(1):
        assert async_to_sync(guard.ensure_live)(inbound=True) is True

    # The sign-in ends. Its notice clears the reuse, so the next push reads
    # the sign-in again and closes the socket at once.
    advance_credential_generation(member.pk)
    guard.expire()
    with django_assert_num_queries(1):
        assert async_to_sync(pushes)(1) == [False]
    consumer.close.assert_awaited_once_with(code=SIGN_IN_ENDED_CLOSE_CODE)


def test_a_reset_notice_closes_only_the_sockets_of_the_ended_sign_ins(monkeypatch):
    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)
    test_id = str(uuid4())
    deliver = membership._notify_user_sockets
    held = []
    # The reset's notice waits at the delivery boundary until it is delivered
    # below.
    monkeypatch.setattr(
        "sockets.membership._notify_user_sockets", lambda *args: held.append(args)
    )

    async def run():
        sockets = [await open_simulation_socket(owner, org, test_id)]
        sockets.append(await open_simulation_socket(member, org, test_id))
        control, old = sockets
        try:
            await sync_to_async(reset_password)(member)
            # The member signs in again, with the new password, before the
            # notice arrives.
            await sync_to_async(member.refresh_from_db)()
            fresh = await open_simulation_socket(member, org, test_id)
            sockets.append(fresh)
            assert held
            for args in held:
                await sync_to_async(deliver)(*args)

            events = await outputs(old)
            assert (frames(events), closed(events)) == ([], [SIGN_IN_ENDED_CLOSE_CODE])
            # Its Redis subscription ends with it, so the two counted below
            # are the fresh sign-in's and the other user's.
            sockets.remove(old)
            await old.disconnect()
            update = await publish_simulation_update(org, test_id, 2)
            assert await fresh.receive_json_from(timeout=10) == update
            assert await control.receive_json_from(timeout=10) == update
        finally:
            await disconnect(*sockets)

    asyncio.run(run())


def test_each_advance_moves_the_generation_on_by_one():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    assert credential_generation(member.pk) == 0
    advance_credential_generation(member.pk)
    advance_credential_generation(member.pk)
    assert credential_generation(member.pk) == 2


@pytest.mark.parametrize("route", ["relay", "prompt-stream", "simulation"])
def test_a_reset_during_the_handshake_closes_the_socket_before_any_frame(route):
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    token = issue_tokens(member)["access"]

    async def run():
        gate = JoinGate(member)
        with gate.installed():
            socket = await connect_through_gate(
                gate, socket_path(route, token, org, workspace)
            )
            try:
                # The reset commits before the socket joins the user's group,
                # so its notice reaches no socket, and the client sends nothing.
                await sync_to_async(reset_password)(member)
                gate.release.set()
                events = await outputs(socket)
            finally:
                await socket.disconnect()
        # Refused at connect: never accepted, and no frame was sent.
        assert kinds(events) == [("websocket.close", SIGN_IN_ENDED_CLOSE_CODE)]

    asyncio.run(run())
    assert credential_generation(member.pk) == 1
