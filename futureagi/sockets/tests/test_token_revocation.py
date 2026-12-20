"""Open sockets close once the access token they were opened with is retired.

Sockets go through the production JWT middleware and URL router with real
access tokens, sent in the subprotocol offer as the browser does. Logout and
password reset go through the real HTTP views; only synthetic account setup
and direct token retirement use the ORM.
"""

import asyncio
import io
import types
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async
from django.core.management import call_command
from django.db import OperationalError
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts.authentication import decrypt_message, generate_encrypted_message
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    PASSWORD_RESET_PURPOSE,
    AuthToken,
    AuthTokenQuerySet,
    AuthTokenType,
)
from accounts.services.token_service import issue_tokens
from sockets.membership import revalidate_user_sockets
from sockets.prompt_stream_consumer import PromptStreamConsumer
from sockets.saml_guard import SamlSocketGuard
from sockets.simulation_consumer import SimulationUpdateConsumer
from sockets.tests.test_membership_revalidation import (  # noqa: F401 - fixture
    APPLICATION,
    WebsocketCommunicator,
    add_membership,
    api_client,
    broadcast,
    closed,
    create_member,
    create_organization,
    frames,
    notify_membership_changed,
    open_direct_socket,
    outputs,
    process_channel_layer,
)
from tfc.middleware import jwt_auth
from tfc.middleware.jwt_auth import AUTH_PROTOCOL, JWTAuthMiddleware, _access_token_id

pytestmark = pytest.mark.django_db(transaction=True)

# The close code for a retired token; clients refresh and reconnect after it.
TOKEN_CLOSE_CODE = 4003
# The token could not be checked; clients reconnect with backoff.
OUTAGE_CLOSE_CODE = 1011
SAML_CLOSE_CODE = 4001
# The token belongs to another account than the browser tab shows; clients do
# not reconnect after it.
ACCOUNT_SWITCHED_CLOSE_CODE = 4001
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


@pytest.mark.parametrize("path", [CONNECT, SIMULATION], ids=["connect", "simulation"])
def test_notice_naming_another_organization_closes_a_socket_on_a_retired_token(
    settings, path
):
    # No client frame is sent and pushes reuse the connect-time check for the
    # whole test, so only the notice can close the socket.
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 3600
    left, _, left_workspace, _ = create_organization()
    stays, _, stays_workspace, _ = create_organization()
    member = create_member(left, left_workspace)
    add_membership(member, stays, stays_workspace)

    async def run():
        token = await sync_to_async(access_token)(member)
        if path == CONNECT:
            socket = await open_connect_socket(token, stays)
        else:
            socket = await open_with_token(
                token, SIMULATION, f"test_id={uuid4()}&organization_id={stays.pk}"
            )
        try:
            await sync_to_async(retire_tokens)(member)
            # The notice names the organization the user left, not this
            # socket's; leaving it retired the user's tokens.
            await notify_membership_changed(member, left)
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await socket.disconnect()

    with patch.object(SimulationUpdateConsumer, "_subscribe_redis", AsyncMock()):
        asyncio.run(run())


async def open_connect_and_prompt_sockets(member, org, workspace):
    return [
        await open_connect_socket(await sync_to_async(access_token)(member), org),
        await open_with_token(
            await sync_to_async(access_token)(member),
            PROMPT_STREAM,
            f"workspace_id={workspace.pk}",
        ),
    ]


def test_clearing_a_users_sessions_closes_their_open_sockets(settings):
    # No client frame is sent and pushes reuse the connect-time check for the
    # whole test, so only the notice can close the sockets.
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 3600
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    def clear_sessions():
        from accounts.views.workspace_management import clear_user_redis_cache

        assert clear_user_redis_cache(member.pk)

    async def run():
        sockets = await open_connect_and_prompt_sockets(member, org, workspace)
        try:
            # Workspace removal, reactivation and account deletion retire the
            # user's tokens through this function.
            await sync_to_async(clear_sessions)()
            for socket in sockets:
                events = await outputs(socket, settle=0.5)
                assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await disconnect(*sockets)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["turn-off", "delete", "bulk-delete"])
def test_token_row_turned_off_or_deleted_closes_its_sockets(settings, change):
    # The row changes through the model, as the Django admin changes it: its
    # form saves the row, its delete button calls ``delete()`` (which marks
    # the row deleted), and its bulk action deletes a queryset. No client
    # frame is sent and pushes reuse the connect-time check for the whole
    # test, so only the notice can close the sockets.
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 3600
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    token = access_token(member)
    row_id = decrypt_message(token)["id"]

    def change_row():
        row = AuthToken.objects.get(id=row_id)
        if change == "turn-off":
            row.is_active = False
            row.save()
        elif change == "delete":
            row.delete()
        else:
            AuthToken.objects.filter(id=row_id).delete()

    async def run():
        sockets = [
            await open_connect_socket(token, org),
            await open_with_token(token, PROMPT_STREAM, f"workspace_id={workspace.pk}"),
        ]
        try:
            await sync_to_async(change_row)()
            for socket in sockets:
                events = await outputs(socket, settle=0.5)
                assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await disconnect(*sockets)

    asyncio.run(run())


@pytest.mark.parametrize("command", ["reset_password", "revoke_unscoped_tokens"])
def test_token_command_closes_the_sockets_of_the_tokens_it_retires(settings, command):
    # No client frame is sent and pushes reuse the connect-time check for the
    # whole test, so only the notice can close the sockets.
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 3600
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    def run_command():
        if command == "reset_password":
            options = {"email": member.email, "password": NEW_PASSWORD}
        else:
            # Covers every access token issued so far.
            created_before = timezone.now() + timedelta(seconds=1)
            options = {"created_before": created_before.isoformat()}
        call_command(command, stdout=io.StringIO(), **options)

    async def run():
        sockets = await open_connect_and_prompt_sockets(member, org, workspace)
        try:
            await sync_to_async(run_command)()
            for socket in sockets:
                events = await outputs(socket, settle=0.5)
                assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
        finally:
            await disconnect(*sockets)

    asyncio.run(run())


def tab_account(user) -> str:
    """The third offer: the account the browser tab shows."""

    return "uid." + quote(str(user.pk), safe="")


@pytest.mark.parametrize(
    "path",
    [CONNECT, PROMPT_STREAM, SIMULATION],
    ids=["connect", "prompt", "simulation"],
)
def test_token_of_another_account_than_the_tab_shows_closes_with_4001(path):
    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)
    query = {
        CONNECT: f"organization_id={org.pk}",
        PROMPT_STREAM: f"workspace_id={workspace.pk}",
        SIMULATION: f"test_id={uuid4()}&organization_id={org.pk}",
    }[path]

    async def run():
        # The stored token is the member's; the tab shows the owner's account.
        token = await sync_to_async(access_token)(member)
        socket = WebsocketCommunicator(
            APPLICATION,
            f"{path}?{query}",
            subprotocols=[*offer(token), tab_account(owner)],
        )
        # Accepted with the protocol selected, so the browser sees the code.
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        try:
            assert await socket.receive_output(timeout=10) == {
                "type": "websocket.close",
                "code": ACCOUNT_SWITCHED_CLOSE_CODE,
                "reason": "account_switched",
            }
        finally:
            await socket.disconnect()

    with patch.object(SimulationUpdateConsumer, "_subscribe_redis", AsyncMock()):
        asyncio.run(run())


def test_token_of_the_account_the_tab_shows_is_admitted():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        token = await sync_to_async(access_token)(member)
        socket = WebsocketCommunicator(
            APPLICATION,
            f"{CONNECT}?organization_id={org.pk}",
            subprotocols=[*offer(token), tab_account(member)],
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        try:
            await socket.send_json_to({"type": "ping"})
            assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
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


def set_last_used(row_id, last_used_at) -> None:
    assert AuthToken.objects.filter(id=row_id).update(last_used_at=last_used_at)


def read_last_used(row_id):
    return AuthToken.objects.get(id=row_id).last_used_at


def test_socket_on_a_token_idle_past_the_window_closes_with_4003():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    token = access_token(member)
    row_id = decrypt_message(token)["id"]

    async def run():
        socket = await open_connect_socket(token, org)
        try:
            idle_since = timezone.now() - timedelta(
                minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES + 1
            )
            await sync_to_async(set_last_used)(row_id, idle_since)
            await socket.send_json_to({"type": "ping"})
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
            # The check reads the row and leaves the timestamp alone.
            assert await sync_to_async(read_last_used)(row_id) == idle_since
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_token_idle_past_the_window_is_refused_at_connect_with_4003():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    token = access_token(member)
    row_id = decrypt_message(token)["id"]
    idle_since = timezone.now() - timedelta(
        minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES + 1
    )
    set_last_used(row_id, idle_since)

    async def run():
        socket = WebsocketCommunicator(
            APPLICATION,
            f"{CONNECT}?organization_id={org.pk}",
            subprotocols=offer(token),
        )
        try:
            # Accepted first, so the browser sees the 4003 and refreshes.
            assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
            # Refusing the token reads the row and leaves the timestamp alone.
            assert await sync_to_async(read_last_used)(row_id) == idle_since
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_socket_on_a_token_used_inside_the_window_stays_open():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    token = access_token(member)
    row_id = decrypt_message(token)["id"]

    async def run():
        socket = await open_connect_socket(token, org)
        try:
            last_used = timezone.now() - timedelta(
                minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES - 60
            )
            await sync_to_async(set_last_used)(row_id, last_used)
            for _ in range(3):
                await socket.send_json_to({"type": "ping"})
                assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
            # Three checks later the timestamp is still the one set above.
            assert await sync_to_async(read_last_used)(row_id) == last_used
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_token_check_outage_closes_with_1011_and_delivers_nothing(settings):
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 0
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)

    async def run():
        socket = await open_connect_socket(
            await sync_to_async(access_token)(member), org
        )
        try:
            # Retired, but the check cannot read that.
            await sync_to_async(retire_tokens)(member)
            with patch.object(
                SamlSocketGuard,
                "_token_is_active",
                new_callable=AsyncMock,
                side_effect=OperationalError("synthetic database outage"),
            ) as check:
                # The check and its immediate re-check both fail: the push is
                # not delivered and the socket closes as unavailable.
                message = {"marker": uuid4().hex}
                await broadcast(org, message)
                events = await outputs(socket, settle=1.0)
                assert (frames(events), closed(events)) == ([], [OUTAGE_CLOSE_CODE])
                assert check.await_count == 2
        finally:
            await socket.disconnect()

    asyncio.run(run())


def test_token_retired_during_the_handshake_closes_with_4003_after_accept():
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    real_decode = jwt_auth.decode_token

    def decode_then_retire(token, **kwargs):
        # The middleware accepts the token; the logout lands before the
        # consumer's own check.
        decoded = real_decode(token, **kwargs)
        retire_tokens(member)
        return decoded

    async def run():
        token = await sync_to_async(access_token)(member)
        socket = WebsocketCommunicator(
            APPLICATION,
            f"{PROMPT_STREAM}?workspace_id={workspace.pk}",
            subprotocols=offer(token),
        )
        try:
            with patch.object(jwt_auth, "decode_token", side_effect=decode_then_retire):
                # Accepted first, so the browser sees the 4003 and refreshes.
                assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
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
    attributes.setdefault("accept", AsyncMock())
    attributes.setdefault("close", AsyncMock())
    return types.SimpleNamespace(
        scope={
            "user": types.SimpleNamespace(id=uuid4()),
            "auth_scope": None,
            "auth_token_id": str(uuid4()),
        },
        **attributes,
    )


def test_retired_token_closes_with_the_reconnect_code_and_stops_work():
    consumer = token_consumer(_on_saml_revoked=AsyncMock())
    guard = SamlSocketGuard(consumer)

    async def run():
        # Admitted at connect, then retired.
        assert await guard.ensure_live(inbound=True)
        assert not await guard.ensure_live(inbound=True)
        # A closed socket is not checked or closed again.
        assert not await guard.ensure_live(inbound=True)

    with patch.object(
        SamlSocketGuard,
        "_token_is_active",
        new_callable=AsyncMock,
        side_effect=[True, False],
    ):
        asyncio.run(run())

    # The consumer accepted the socket itself; the guard only closes it.
    consumer.accept.assert_not_awaited()
    consumer.close.assert_awaited_once_with(code=TOKEN_CLOSE_CODE)
    consumer._on_saml_revoked.assert_awaited_once()
    assert guard.revoked


def test_token_retired_before_accept_is_accepted_then_closed_with_4003():
    calls = []
    consumer = token_consumer(
        accept=AsyncMock(side_effect=lambda: calls.append("accept")),
        close=AsyncMock(side_effect=lambda code: calls.append(("close", code))),
    )
    guard = SamlSocketGuard(consumer)

    with patch.object(
        SamlSocketGuard, "_token_is_active", new_callable=AsyncMock, return_value=False
    ):
        # The consumer's connect-time check; it has not accepted yet.
        assert not asyncio.run(guard.ensure_live(inbound=True))

    assert calls == ["accept", ("close", TOKEN_CLOSE_CODE)]
    assert guard.revoked


OUTAGE = OperationalError("synthetic database outage")


def test_failed_token_check_at_connect_accepts_then_closes_with_1011():
    calls = []
    consumer = token_consumer(
        accept=AsyncMock(side_effect=lambda: calls.append("accept")),
        close=AsyncMock(side_effect=lambda code: calls.append(("close", code))),
        _on_saml_revoked=AsyncMock(),
    )
    guard = SamlSocketGuard(consumer)

    with patch.object(
        SamlSocketGuard, "_token_is_active", new_callable=AsyncMock, side_effect=OUTAGE
    ) as check:
        # The consumer's connect-time check; it has not accepted yet.
        assert not asyncio.run(guard.ensure_live(inbound=True))

    # No re-check at connect: accepted only so the browser sees the 1011.
    assert check.await_count == 1
    assert calls == ["accept", ("close", OUTAGE_CLOSE_CODE)]
    assert guard.closed
    assert not guard.revoked
    consumer._on_saml_revoked.assert_not_awaited()


@pytest.mark.parametrize("inbound", [True, False], ids=["frame", "push"])
def test_failed_token_check_rechecked_at_once_delivers_on_success(settings, inbound):
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 0
    consumer = token_consumer()
    guard = SamlSocketGuard(consumer)

    async def run():
        # Admitted at connect.
        assert await guard.ensure_live(inbound=True)
        # Each error is followed by one immediate re-check that succeeds, so
        # the frame or push goes through and the socket stays open.
        assert await guard.ensure_live(inbound=inbound)
        assert await guard.ensure_live(inbound=inbound)

    with patch.object(
        SamlSocketGuard,
        "_token_is_active",
        new_callable=AsyncMock,
        side_effect=[True, OUTAGE, True, OUTAGE, True],
    ) as check:
        asyncio.run(run())

    assert check.await_count == 5
    consumer.accept.assert_not_awaited()
    consumer.close.assert_not_awaited()
    assert not guard.revoked
    assert not guard.closed


def test_two_failed_token_checks_in_a_row_close_with_1011_not_revoked():
    consumer = token_consumer(_on_saml_revoked=AsyncMock())
    guard = SamlSocketGuard(consumer)

    async def run():
        assert await guard.ensure_live(inbound=True)
        # The check and its re-check fail: nothing is delivered.
        assert not await guard.ensure_live(inbound=True)
        # A closed socket is not checked or closed again.
        assert not await guard.ensure_live(inbound=False)
        assert not await guard.ensure_live(inbound=True)

    with patch.object(
        SamlSocketGuard,
        "_token_is_active",
        new_callable=AsyncMock,
        side_effect=[True, OUTAGE, OUTAGE],
    ) as check:
        asyncio.run(run())

    assert check.await_count == 3
    # Admitted by then, so the consumer already accepted the socket.
    consumer.accept.assert_not_awaited()
    consumer.close.assert_awaited_once_with(code=OUTAGE_CLOSE_CODE)
    assert guard.closed
    assert not guard.revoked
    # The sign-in was not refused, so the consumer's work is not stopped.
    consumer._on_saml_revoked.assert_not_awaited()


def test_concurrent_failed_token_checks_share_one_error_allowance(settings):
    """A second error while the first error's re-check is pending closes."""

    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 0
    consumer = token_consumer(_on_saml_revoked=AsyncMock())
    guard = SamlSocketGuard(consumer)

    async def run():
        assert await guard.ensure_live(inbound=True)
        # A frame and a push both hit the outage before either re-check runs.
        return await asyncio.gather(
            guard.ensure_live(inbound=True),
            guard.ensure_live(inbound=False),
        )

    with patch.object(
        SamlSocketGuard,
        "_token_is_active",
        new_callable=AsyncMock,
        side_effect=[True, OUTAGE, OUTAGE, True],
    ) as check:
        results = asyncio.run(run())

    # Nothing is delivered and no re-check runs: two errors in a row close.
    assert results == [False, False]
    assert check.await_count == 3
    consumer.close.assert_awaited_once_with(code=OUTAGE_CLOSE_CODE)
    assert guard.closed
    assert not guard.revoked
    consumer._on_saml_revoked.assert_not_awaited()


def test_failed_token_check_long_after_the_last_success_closes_at_once():
    consumer = token_consumer(_on_saml_revoked=AsyncMock())
    guard = SamlSocketGuard(consumer)

    async def run():
        assert await guard.ensure_live(inbound=True)
        # The last successful check is now more than 60 s old.
        guard._last_good_token_check_at -= 61
        assert not await guard.ensure_live(inbound=True)

    with patch.object(
        SamlSocketGuard,
        "_token_is_active",
        new_callable=AsyncMock,
        side_effect=[True, OUTAGE],
    ) as check:
        asyncio.run(run())

    # No re-check.
    assert check.await_count == 2
    consumer.close.assert_awaited_once_with(code=OUTAGE_CLOSE_CODE)
    assert guard.closed
    assert not guard.revoked
    consumer._on_saml_revoked.assert_not_awaited()


def test_recheck_that_finds_the_token_retired_closes_with_4003():
    consumer = token_consumer(_on_saml_revoked=AsyncMock())
    guard = SamlSocketGuard(consumer)

    async def run():
        assert await guard.ensure_live(inbound=True)
        assert not await guard.ensure_live(inbound=True)

    with patch.object(
        SamlSocketGuard,
        "_token_is_active",
        new_callable=AsyncMock,
        side_effect=[True, OUTAGE, False],
    ):
        asyncio.run(run())

    consumer.close.assert_awaited_once_with(code=TOKEN_CLOSE_CODE)
    consumer._on_saml_revoked.assert_awaited_once()
    assert guard.revoked


@pytest.mark.parametrize("cause", ["outage", "retired"])
def test_prompt_stream_runs_survive_an_outage_close_but_not_a_retired_token(cause):
    consumer = PromptStreamConsumer()
    consumer.scope = {
        "type": "websocket",
        "user": types.SimpleNamespace(id=uuid4()),
        "auth_scope": None,
        "auth_token_id": str(uuid4()),
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    second = [OUTAGE, OUTAGE] if cause == "outage" else [False]

    async def run():
        assert await consumer._guard.ensure_live(inbound=True)
        task = consumer._create_task(asyncio.sleep(3600))
        try:
            assert not await consumer._guard.ensure_live(inbound=True)
            await consumer.disconnect(OUTAGE_CLOSE_CODE)
            # Let a requested cancellation take effect.
            for _ in range(3):
                await asyncio.sleep(0)
            return task.cancelled()
        finally:
            task.cancel()

    with patch.object(
        SamlSocketGuard,
        "_token_is_active",
        new_callable=AsyncMock,
        side_effect=[True, *second],
    ):
        cancelled = asyncio.run(run())

    if cause == "outage":
        # A run the server could not re-authorize keeps going; its output is
        # saved and the client reconnects.
        assert not cancelled
        assert not consumer._guard.revoked
        consumer.close.assert_awaited_once_with(code=OUTAGE_CLOSE_CODE)
    else:
        assert cancelled
        assert consumer._guard.revoked
        consumer.close.assert_awaited_once_with(code=TOKEN_CLOSE_CODE)


@pytest.mark.parametrize("check", ["unavailable", "refused"])
def test_simulation_socket_stops_forwarding_only_once_a_notice_closes_it(
    settings, check
):
    """A notice's forced SAML check that cannot complete leaves the socket
    open and pending, so its simulation updates keep their subscription; a
    refused credential closes the socket and stops them."""

    from accounts.saml_credential import SamlCredentialInvalid

    settings.SAML_SOCKET_UNAVAILABLE_CLOSE_SECONDS = 60
    consumer = SimulationUpdateConsumer()
    consumer.scope = {
        "type": "websocket",
        "user": types.SimpleNamespace(id=uuid4()),
        "auth_scope": types.SimpleNamespace(org_id=uuid4()),
        "auth_token_id": str(uuid4()),
    }
    consumer.organization_id = str(uuid4())
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    forced = (
        OUTAGE if check == "unavailable" else SamlCredentialInvalid("idp_unavailable")
    )

    async def run():
        # Admitted at connect, with a running subscription.
        assert await consumer._guard.ensure_live(inbound=True)
        task = asyncio.create_task(asyncio.sleep(3600))
        consumer._subscriber_task = task
        try:
            # The notice names another organization, so only the sign-in is
            # rechecked.
            await consumer.membership_changed({"organization_id": str(uuid4())})
            for _ in range(3):
                await asyncio.sleep(0)
            guard = consumer._guard
            return {
                "forwarding": not task.done() and consumer._subscriber_task is task,
                "pending": guard.pending,
                "revoked": guard.revoked,
                "closed": guard.closed,
            }
        finally:
            # Cancels the window check the pending socket scheduled.
            consumer._guard.stop()
            task.cancel()

    with patch.object(
        SamlSocketGuard,
        "_validate",
        new_callable=AsyncMock,
        side_effect=[None, forced],
    ):
        state = asyncio.run(run())

    if check == "unavailable":
        assert state == {
            "forwarding": True,
            "pending": True,
            "revoked": False,
            "closed": False,
        }
        consumer.close.assert_not_awaited()
    else:
        assert state["revoked"]
        assert not state["forwarding"]
        consumer.close.assert_awaited_once_with(code=SAML_CLOSE_CODE)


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


def test_forced_check_runs_the_saml_credential_check_now(settings):
    from accounts.saml_credential import SamlCredentialInvalid

    # A push would reuse the last check for the whole test.
    settings.SAML_SOCKET_REVALIDATE_SECONDS = 3600
    consumer = token_consumer()
    consumer.scope["auth_scope"] = types.SimpleNamespace(org_id=uuid4())
    guard = SamlSocketGuard(consumer)

    async def run():
        # Admitted at connect.
        assert await guard.ensure_live(inbound=True)
        # A notification rechecks the credential at once, without waiting
        # for the push interval, and refuses it.
        assert not await guard.ensure_token_live()

    with (
        patch.object(
            SamlSocketGuard,
            "_validate",
            new_callable=AsyncMock,
            side_effect=[None, SamlCredentialInvalid("idp_generation")],
        ) as saml,
        patch.object(
            SamlSocketGuard, "_token_is_active", new_callable=AsyncMock
        ) as token_check,
    ):
        asyncio.run(run())

    assert saml.await_count == 2
    token_check.assert_not_awaited()
    consumer.close.assert_awaited_once_with(code=SAML_CLOSE_CODE)
    assert guard.revoked


def test_forced_check_keeps_a_saml_socket_whose_credential_holds():
    consumer = token_consumer()
    consumer.scope["auth_scope"] = types.SimpleNamespace(org_id=uuid4())
    guard = SamlSocketGuard(consumer)

    with patch.object(SamlSocketGuard, "_validate", new_callable=AsyncMock) as saml:
        assert asyncio.run(guard.ensure_token_live())

    saml.assert_awaited_once()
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


@pytest.mark.parametrize(
    "manager_name", ["objects", "all_objects", "no_workspace_objects"]
)
def test_authtoken_bulk_delete_uses_fast_delete_and_notifies_once_per_user(
    manager_name,
):
    from django.db import connection
    from django.db.models.signals import post_delete, pre_delete
    from django.test.utils import CaptureQueriesContext

    assert not pre_delete.has_listeners(AuthToken)
    assert not post_delete.has_listeners(AuthToken)

    manager = getattr(AuthToken, manager_name)
    assert isinstance(manager.all(), AuthTokenQuerySet)

    _, user, _, _ = create_organization()
    for _ in range(5):
        AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )

    with (
        patch("sockets.membership.revalidate_user_sockets") as mock_revalidate,
        CaptureQueriesContext(connection) as queries,
    ):
        deleted_count, _ = manager.filter(user=user).delete()

    assert deleted_count == 5
    mock_revalidate.assert_called_once_with(user.pk)
    delete_sqls = [
        q["sql"] for q in queries if q["sql"].lstrip().upper().startswith("DELETE")
    ]
    assert len(delete_sqls) == 1


def test_logout_sends_single_socket_close_notice():
    _, user, _, _ = create_organization()
    token = access_token(user)

    with (
        patch("sockets.membership.close_sockets_for_tokens") as mock_close,
        patch("sockets.membership.revalidate_user_sockets") as mock_revalidate,
        patch("sockets.signals.revalidate_user_sockets") as mock_signal_revalidate,
    ):
        resp = api_client().post(
            "/accounts/logout/",
            HTTP_AUTHORIZATION="Bearer " + token,
        )

    assert resp.status_code == 200
    assert mock_close.call_count == 1
    assert mock_revalidate.call_count == 0
    assert mock_signal_revalidate.call_count == 0
