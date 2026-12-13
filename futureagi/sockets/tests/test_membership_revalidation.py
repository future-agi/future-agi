"""Open relay sockets follow the user's current organization membership.

Sockets go through the production JWT middleware and URL router with real
access tokens. Relay sends and membership changes go through the real HTTP
views; only synthetic account setup uses the ORM directly.
"""

import asyncio
import json
import types
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from model_hub.models.run_prompt import PromptTemplate
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.org_scope import organization_membership_is_active
from sockets.routing import websocket_urlpatterns
from tfc.constants.levels import Level
from tfc.middleware.jwt_auth import JWTAuthMiddleware
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.websocket_relay_auth import relay_headers

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "Synthetic-socket-membership-password"
# The close code for a socket whose organization no longer authorizes the user;
# the frontend does not reconnect after it.
MEMBERSHIP_CLOSE_CODE = 4002
# The close code for a socket opened with an access token that was retired.
TOKEN_CLOSE_CODE = 4003
APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


@pytest.fixture(autouse=True)
def process_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


def create_organization():
    """Return ``(org, owner, workspace, system_key)`` for a synthetic tenant."""

    suffix = uuid4().hex
    org = Organization.objects.create(name=f"Synthetic socket tenant {suffix}")
    set_workspace_context(organization=org)
    try:
        owner = User.objects.create_user(
            email=f"owner-{suffix}@example.invalid",
            password=PASSWORD,
            name="Synthetic Owner",
            organization=org,
            organization_role="Owner",
        )
        workspace = Workspace.no_workspace_objects.create(
            name="Synthetic Workspace",
            organization=org,
            created_by=owner,
            is_active=True,
            is_default=True,
        )
        add_membership(owner, org, workspace, role="Owner", level=Level.OWNER)
        key = OrgApiKey.no_workspace_objects.create(
            name="Synthetic socket relay",
            organization=org,
            workspace=workspace,
            type="system",
            enabled=True,
        )
        return org, owner, workspace, key
    finally:
        clear_workspace_context()


def add_membership(user, org, workspace, *, role="Member", level=Level.MEMBER):
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, role=role, level=level, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        organization_membership=membership,
        role="Workspace Admin" if level >= Level.OWNER else "Workspace Member",
        level=Level.WORKSPACE_ADMIN if level >= Level.OWNER else Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    return membership


def create_member(org, workspace):
    suffix = uuid4().hex
    set_workspace_context(organization=org)
    try:
        member = User.objects.create_user(
            email=f"member-{suffix}@example.invalid",
            password=PASSWORD,
            name="Synthetic Member",
            organization=org,
            organization_role="Member",
        )
        add_membership(member, org, workspace)
        return member
    finally:
        clear_workspace_context()


def create_template(org, workspace):
    """Return the id of a prompt template in ``workspace``.

    A targeted subscription names a template the subscriber may open, as the
    prompt editor does; a UUID that names no template is refused.
    """

    set_workspace_context(organization=org)
    try:
        template = PromptTemplate.no_workspace_objects.create(
            name=f"Synthetic socket template {uuid4().hex}",
            organization=org,
            workspace=workspace,
        )
        return str(template.id)
    finally:
        clear_workspace_context()


def api_client():
    # Test settings omit WorkspaceContextMiddleware, which clears the previous
    # request's workspace context in production; requests here span tenants.
    clear_workspace_context()
    return APIClient()


def bearer(user):
    return {"HTTP_AUTHORIZATION": "Bearer " + issue_tokens(user)["access"]}


def relay(key, target=None):
    """Publish through the real relay endpoint with the tenant's system key."""

    message = {"alert_title": "Synthetic notification", "marker": uuid4().hex}
    body: dict[str, object] = {"message": message}
    if target:
        body.update(send_to_uuid=True, uuid=target)
        message["uuid"] = target
    raw = json.dumps(body).encode()
    response = api_client().post(
        "/call-websocket/",
        raw,
        content_type="application/json",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        **{
            "HTTP_" + name.upper().replace("-", "_"): value
            for name, value in relay_headers(key.organization_id, raw).items()
        },
    )
    assert response.status_code == 200, response.content
    return message


def remove_member(owner, member):
    response = api_client().delete(
        "/accounts/organization/members/remove/",
        {"user_id": str(member.pk)},
        format="json",
        **bearer(owner),
    )
    assert response.status_code == 200, response.content
    assert not organization_membership_is_active(member.pk, owner.organization_id)


def deactivate_member(owner, member):
    response = api_client().post(
        "/accounts/user/deactivate/",
        {"user_id": str(member.pk)},
        format="json",
        **bearer(owner),
    )
    assert response.status_code == 200, response.content
    assert not organization_membership_is_active(member.pk, owner.organization_id)


async def open_socket(user, org, target=None):
    token = await sync_to_async(lambda: issue_tokens(user)["access"])()
    socket = WebsocketCommunicator(
        APPLICATION, f"/ws/connect/?token={token}&organization_id={org.pk}"
    )
    connected, code = await socket.connect(timeout=10)
    assert connected, code
    await socket.send_json_to({"type": "ping"})
    assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
    if target:
        await socket.send_json_to({"type": "subscribe", "uuid": target})
        confirmed = await socket.receive_json_from(timeout=10)
        assert confirmed["current_subscription"] == f"ws2.{org.pk}.{target}"
    return socket


async def assert_subscription_refused(socket, target):
    """Another organization's template is refused without joining its group."""

    await socket.send_json_to({"type": "subscribe", "uuid": target})
    assert await socket.receive_json_from(timeout=10) == {
        "type": "error",
        "message": "Subscription unavailable",
    }


async def outputs(socket, settle=1.0):
    """Return every ASGI event the socket emits until it is quiet for ``settle``."""

    events = []
    while not await socket.receive_nothing(timeout=settle):
        events.append(await socket.receive_output(timeout=5))
    return events


def frames(events):
    return [json.loads(e["text"]) for e in events if e["type"] == "websocket.send"]


def closed(events):
    return [e.get("code") for e in events if e["type"] == "websocket.close"]


async def disconnect(*sockets):
    for socket in sockets:
        await socket.disconnect()


@pytest.mark.parametrize("targeted", [False, True], ids=["broadcast", "targeted"])
def test_relay_reaches_only_the_sending_organization(targeted):
    org, owner, workspace, key = create_organization()
    other_org, other_owner, _, _ = create_organization()
    member = create_member(org, workspace)
    target = create_template(org, workspace) if targeted else None

    async def run():
        own = await open_socket(owner, org, target)
        peer = await open_socket(member, org, target)
        other = await open_socket(other_owner, other_org)
        try:
            if target:
                await assert_subscription_refused(other, target)
            message = await sync_to_async(relay)(key, target)
            assert await own.receive_json_from(timeout=10) == message
            assert await peer.receive_json_from(timeout=10) == message
            assert await other.receive_nothing(timeout=0.5)
        finally:
            await disconnect(own, peer, other)

    asyncio.run(run())


def test_open_socket_closes_when_membership_is_removed():
    org, owner, workspace, key = create_organization()
    other_org, other_owner, other_workspace, other_key = create_organization()
    member = create_member(org, workspace)
    target = create_template(org, workspace)
    other_target = create_template(other_org, other_workspace)

    async def run():
        own = await open_socket(owner, org, target)
        removed = await open_socket(member, org, target)
        other = await open_socket(other_owner, other_org, other_target)
        try:
            before = await sync_to_async(relay)(key)
            assert await removed.receive_json_from(timeout=10) == before
            assert await own.receive_json_from(timeout=10) == before

            await sync_to_async(remove_member)(owner, member)
            sent = [
                await sync_to_async(relay)(key),
                await sync_to_async(relay)(key, target),
            ]
            # The organization's remaining member is the positive control.
            for message in sent:
                assert await own.receive_json_from(timeout=10) == message
            events = await outputs(removed)
            assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
            # Another tenant's targeted socket is unaffected.
            other_message = await sync_to_async(relay)(other_key, other_target)
            assert await other.receive_json_from(timeout=10) == other_message
        finally:
            await disconnect(own, removed, other)

    asyncio.run(run())


def test_open_socket_closes_when_member_is_deactivated_in_bulk():
    org, owner, workspace, key = create_organization()
    elsewhere, _, elsewhere_workspace, _ = create_organization()
    member = create_member(org, workspace)
    # A membership elsewhere keeps the account active, so only the
    # organization's membership rows change.
    add_membership(member, elsewhere, elsewhere_workspace)
    target = create_template(org, workspace)

    async def run():
        own = await open_socket(owner, org, target)
        deactivated = await open_socket(member, org, target)
        try:
            await sync_to_async(deactivate_member)(owner, member)
            sent = [
                await sync_to_async(relay)(key),
                await sync_to_async(relay)(key, target),
            ]
            for message in sent:
                assert await own.receive_json_from(timeout=10) == message
            events = await outputs(deactivated)
            assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
        finally:
            await disconnect(own, deactivated)

    asyncio.run(run())
    assert User.objects.get(pk=member.pk).is_active


def test_removal_closes_the_users_socket_in_another_organization_at_once(settings):
    # Removal retires every access token of the user. The socket bound to the
    # organization the user stays in closes as signed out, not for membership,
    # when the removal commits. No client frame is sent and pushes reuse the
    # connect-time check for the whole test, so only the removal's notice can
    # close it.
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 3600
    org, owner, workspace, _ = create_organization()
    elsewhere, _, elsewhere_workspace, elsewhere_key = create_organization()
    member = create_member(org, workspace)
    add_membership(member, elsewhere, elsewhere_workspace)
    target = create_template(elsewhere, elsewhere_workspace)

    async def run():
        remaining = await open_socket(member, elsewhere, target)
        try:
            await sync_to_async(remove_member)(owner, member)
            events = await outputs(remaining)
            assert (frames(events), closed(events)) == ([], [TOKEN_CLOSE_CODE])
            # Nothing is delivered to it afterwards.
            for message_target in (None, target):
                await sync_to_async(relay)(elsewhere_key, message_target)
            assert await remaining.receive_nothing(timeout=0.5)
        finally:
            await disconnect(remaining)

    asyncio.run(run())
    # The membership that remains is still active; only the sign-in ended.
    assert organization_membership_is_active(member.pk, elsewhere.pk)
    assert not access_tokens_active(member)


def access_tokens_active(user) -> bool:
    from accounts.models.auth_token import AuthToken, AuthTokenType

    return AuthToken.objects.filter(
        user=user, auth_type=AuthTokenType.ACCESS.value, is_active=True
    ).exists()


def invite_pending(user, org, inviter):
    """Invite ``user`` to ``org``: an open offer and its waiting, inactive
    membership, as an invite to an existing account leaves them."""

    from accounts.models.organization_invite import OrganizationInvite

    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, role="Member", level=Level.MEMBER, is_active=False
    )
    OrganizationInvite.no_workspace_objects.create(
        organization=org,
        target_email=user.email,
        level=Level.MEMBER,
        invited_by=inviter,
        accepted_by=user,
    )


def test_removing_a_pending_invite_leaves_the_users_other_sign_ins_alone(settings):
    # MemberRemove reads the target row with ``OrganizationMembership.objects``,
    # which skips only deleted rows, so it finds and removes the invite's
    # inactive membership. Pushes recheck the token every time, so a retired
    # token would close the socket at the first push below.
    settings.SOCKET_TOKEN_REVALIDATE_SECONDS = 0
    org, owner, _, _ = create_organization()
    elsewhere, _, elsewhere_workspace, elsewhere_key = create_organization()
    member = create_member(elsewhere, elsewhere_workspace)

    async def run():
        # Opened first: issuing a token accepts the user's open invites.
        socket = await open_socket(member, elsewhere)
        try:
            await sync_to_async(invite_pending)(member, org, owner)
            await sync_to_async(remove_member)(owner, member)
            message = await sync_to_async(relay)(elsewhere_key)
            assert await socket.receive_json_from(timeout=10) == message
            await socket.send_json_to({"type": "ping"})
            assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
        finally:
            await disconnect(socket)

    asyncio.run(run())
    assert access_tokens_active(member)
    assert organization_membership_is_active(member.pk, elsewhere.pk)


def test_removal_notifies_sockets_only_after_the_users_tokens_are_retired(monkeypatch):
    from accounts.models.auth_token import AuthToken, AuthTokenType
    from sockets import membership

    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)
    issue_tokens(member)
    active_tokens = AuthToken.objects.filter(
        user=member, auth_type=AuthTokenType.ACCESS.value, is_active=True
    )
    assert active_tokens.exists()
    notify = membership._notify_user_sockets
    tokens_active_at_notice = []

    def record(user_id, organization_id):
        if user_id == str(member.pk):
            tokens_active_at_notice.append(active_tokens.exists())
        notify(user_id, organization_id)

    monkeypatch.setattr(membership, "_notify_user_sockets", record)
    remove_member(owner, member)

    # Each notice makes the user's sockets recheck their tokens; a recheck
    # that ran before the tokens were retired would keep a socket open.
    assert tokens_active_at_notice
    assert not any(tokens_active_at_notice)


@pytest.mark.parametrize("targeted", [False, True], ids=["broadcast", "targeted"])
def test_delivery_revalidates_membership_without_a_notification(
    settings, monkeypatch, targeted
):
    settings.SOCKET_MEMBERSHIP_REVALIDATE_SECONDS = 0
    # A template subscription reuses a positive check on its own interval.
    monkeypatch.setattr("sockets.membership.TEMPLATE_REVALIDATE_SECONDS", 0)
    org, owner, workspace, key = create_organization()
    member = create_member(org, workspace)
    target = create_template(org, workspace) if targeted else None

    def deactivate_rows():
        # A queryset update sends no model signal.
        updated = OrganizationMembership.no_workspace_objects.filter(
            user=member, organization=org
        ).update(is_active=False)
        assert updated == 1

    async def run():
        own = await open_socket(owner, org, target)
        socket = await open_socket(member, org, target)
        try:
            before = await sync_to_async(relay)(key, target)
            assert await socket.receive_json_from(timeout=10) == before
            assert await own.receive_json_from(timeout=10) == before

            await sync_to_async(deactivate_rows)()
            after = await sync_to_async(relay)(key, target)
            assert await own.receive_json_from(timeout=10) == after
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
        finally:
            await disconnect(own, socket)

    asyncio.run(run())


def test_client_frames_are_not_relayed_to_subscribers():
    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)
    target = create_template(org, workspace)

    async def run():
        own = await open_socket(owner, org, target)
        peer = await open_socket(member, org, target)
        try:
            await peer.send_json_to(
                {"type": "peer_msg", "uuid": target, "data": {"marker": "x"}}
            )
            assert await peer.receive_json_from(timeout=10) == {
                "type": "error",
                "message": "Unsupported message type.",
            }
            assert await own.receive_nothing(timeout=0.5)
            # Keep-alive and subscription control frames still work.
            await peer.send_json_to({"type": "ping", "uuid": target})
            assert await peer.receive_json_from(timeout=10) == {"type": "pong"}
            assert await own.receive_nothing(timeout=0.5)
            await peer.send_json_to({"type": "unsubscribe", "uuid": target})
            confirmed = await peer.receive_json_from(timeout=10)
            assert confirmed["type"] == "unsubscription_confirmed"
        finally:
            await disconnect(own, peer)

    asyncio.run(run())


def test_unknown_uuid_target_is_denied():
    org, owner, _, key = create_organization()
    target = str(uuid4())

    async def run():
        socket = await open_socket(owner, org)
        try:
            await socket.send_json_to({"type": "subscribe", "uuid": target})
            assert await socket.receive_json_from(timeout=10) == {
                "type": "subscription_denied",
                "uuid": target,
                "reason": "unknown_target",
                "message": "Subscription unavailable",
            }
            # The socket did not join the target's group.
            await sync_to_async(relay)(key, target)
            assert await socket.receive_nothing(timeout=0.5)
            # The socket stays open for organization traffic.
            message = await sync_to_async(relay)(key)
            assert await socket.receive_json_from(timeout=10) == message
        finally:
            await disconnect(socket)

    asyncio.run(run())


def test_deleted_sole_membership_disables_legacy_fk_on_connect_and_revalidation(user):
    from sockets.org_scope import membership_organization

    assert membership_organization(user) == user.organization
    assert organization_membership_is_active(user.pk, user.organization_id)
    rows = OrganizationMembership.no_workspace_objects.filter(user=user)
    assert rows.update(deleted=True) == 1
    # Retaining both the user FK and the membership's active flag does not
    # make this account legacy: a deleted membership records removal.
    assert (
        membership_organization(user),
        organization_membership_is_active(user.pk, user.organization_id),
    ) == (None, False)


def _membership_state(state):
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    rows = OrganizationMembership.no_workspace_objects.filter(user=member)
    if state == "inactive-row":
        rows.update(is_active=False)
    elif state == "legacy-no-rows":
        OrganizationMembership._base_manager.filter(user=member).delete()
    elif state == "inactive-account":
        User.objects.filter(pk=member.pk).update(is_active=False)
    elif state == "row-elsewhere-only":
        elsewhere, _, elsewhere_workspace, _ = create_organization()
        rows.update(is_active=False)
        add_membership(member, elsewhere, elsewhere_workspace)
    return member, org


@pytest.mark.parametrize(
    "state, expected",
    [
        ("active-row", True),
        ("inactive-row", False),
        ("legacy-no-rows", True),
        ("inactive-account", False),
        ("row-elsewhere-only", False),
    ],
)
def test_membership_check_matches_connect_rules(state, expected):
    from sockets.org_scope import organization_membership_is_active

    member, org = _membership_state(state)
    assert organization_membership_is_active(member.pk, org.pk) is expected


class FakeClock:
    """A monotonic clock the membership checks read instead of the real one."""

    def __init__(self):
        import time

        # Half-second steps stay exact regardless of the runner's uptime.
        self.now = 1000.0
        self.module = types.SimpleNamespace(monotonic=self.monotonic, time=time.time)

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_membership_clock_reaches_the_interval_boundary_exactly(monkeypatch):
    from sockets.membership import DEFAULT_REVALIDATE_SECONDS

    with monkeypatch.context() as patch:
        patch.setattr("time.monotonic", lambda: 1019.1)
        clock = FakeClock()

    start = clock.now
    clock.advance(9.5)
    clock.advance(0.5)
    elapsed = clock.now - start
    assert elapsed >= DEFAULT_REVALIDATE_SECONDS


@pytest.fixture
def membership_clock(monkeypatch):
    clock = FakeClock()
    for module in ("sockets.membership", "sockets.consumer"):
        monkeypatch.setattr(f"{module}.time", clock.module)
    return clock


def deactivate_membership_rows(user, org):
    """Deactivate the user's membership without a model signal."""

    updated = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=org
    ).update(is_active=False)
    assert updated == 1


async def broadcast(org, message):
    from channels.layers import get_channel_layer

    await get_channel_layer().group_send(
        f"ws2.{org.pk}",
        {
            "type": "send_data",
            "target": {"kind": "organization", "id": str(org.pk)},
            "data": message,
        },
    )


async def notify_membership_changed(user, org):
    from channels.layers import get_channel_layer

    from sockets.membership import MEMBERSHIP_CHANGED_EVENT, user_socket_group

    await get_channel_layer().group_send(
        user_socket_group(user.pk),
        {"type": MEMBERSHIP_CHANGED_EVENT, "organization_id": str(org.pk)},
    )


async def open_direct_socket(user, org, *, saml):
    """Open a DataConsumer with a prepared scope (``saml`` adds an auth scope)."""

    from sockets.consumer import DataConsumer

    socket = WebsocketCommunicator(
        DataConsumer.as_asgi(), f"/ws/connect/?organization_id={org.pk}"
    )
    socket.scope["user"] = user
    if saml:
        socket.scope["auth_scope"] = types.SimpleNamespace(org_id=org.pk)
        socket.scope["auth_token_id"] = uuid4()
    connected, code = await socket.connect(timeout=10)
    assert connected, code
    return socket


@pytest.mark.parametrize("saml", [False, True], ids=["session", "saml"])
@pytest.mark.parametrize("outcome", ["membership-kept", "membership-removed"])
def test_failed_forced_recheck_delivers_nothing_until_a_check_succeeds(saml, outcome):
    from unittest.mock import AsyncMock, patch

    from django.db import OperationalError

    from sockets.org_scope import organization_membership_is_active
    from sockets.saml_guard import SamlSocketGuard

    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    database = {"available": True}

    def membership_check(user_id, organization_id):
        if not database["available"]:
            raise OperationalError("synthetic database outage")
        return organization_membership_is_active(user_id, organization_id)

    async def run():
        socket = await open_direct_socket(member, org, saml=saml)
        try:
            first = {"marker": uuid4().hex}
            await broadcast(org, first)
            assert await socket.receive_json_from(timeout=10) == first

            database["available"] = False
            await notify_membership_changed(member, org)
            assert await socket.receive_nothing(timeout=0.5)
            during = {"marker": uuid4().hex}
            await broadcast(org, during)
            assert frames(await outputs(socket, settle=0.5)) == []

            if outcome == "membership-removed":
                await sync_to_async(deactivate_membership_rows)(member, org)
            database["available"] = True
            after = {"marker": uuid4().hex}
            await broadcast(org, after)
            events = await outputs(socket, settle=0.5)
            if outcome == "membership-removed":
                assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
            else:
                assert (frames(events), closed(events)) == ([after], [])
        finally:
            await socket.disconnect()

    with (
        patch.object(
            SamlSocketGuard, "_validate", new_callable=AsyncMock
        ) as saml_check,
        patch(
            "sockets.membership.organization_membership_is_active",
            side_effect=membership_check,
        ),
    ):
        asyncio.run(run())
    if saml:
        # Connect, then the first push after the notification: the cached
        # credential check is not reused once membership has changed.
        assert saml_check.await_count == 2


def test_delivery_rechecks_membership_after_the_default_interval(membership_clock):
    from unittest.mock import patch

    from sockets.membership import DEFAULT_REVALIDATE_SECONDS
    from sockets.org_scope import organization_membership_is_active

    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    checks = []

    def membership_check(user_id, organization_id):
        checks.append(membership_clock.now)
        return organization_membership_is_active(user_id, organization_id)

    async def run():
        socket = await open_direct_socket(member, org, saml=False)
        try:
            await sync_to_async(deactivate_membership_rows)(member, org)
            # Within the interval the result from connect is reused.
            membership_clock.advance(DEFAULT_REVALIDATE_SECONDS - 0.5)
            cached = {"marker": uuid4().hex}
            await broadcast(org, cached)
            assert await socket.receive_json_from(timeout=10) == cached
            assert checks == []

            membership_clock.advance(0.5)
            await broadcast(org, {"marker": uuid4().hex})
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
            assert len(checks) == 1
        finally:
            await socket.disconnect()

    assert DEFAULT_REVALIDATE_SECONDS == 10
    with patch(
        "sockets.membership.organization_membership_is_active",
        side_effect=membership_check,
    ):
        asyncio.run(run())


async def open_simulation_socket(user, org, test_id):
    token = await sync_to_async(lambda: issue_tokens(user)["access"])()
    socket = WebsocketCommunicator(
        APPLICATION,
        f"/ws/simulation-updates/?token={token}&test_id={test_id}"
        f"&organization_id={org.pk}",
    )
    connected, code = await socket.connect(timeout=10)
    assert connected, code
    return socket


async def publish_simulation_update(org, test_id, subscribers):
    """Publish once ``subscribers`` sockets listen; return the message sent."""

    import redis.asyncio as aioredis
    from django.conf import settings

    channel = f"simulation_updates:{org.pk}:{test_id}"
    message = {"type": "simulation_update", "data": {"marker": uuid4().hex}}
    client = aioredis.from_url(settings.REDIS_URL)
    try:
        for _ in range(200):
            [(_, listening)] = await client.pubsub_numsub(channel)
            if listening >= subscribers:
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("simulation sockets did not subscribe")
        await client.publish(channel, json.dumps(message))
    finally:
        await client.aclose()
    return message


def test_open_simulation_socket_closes_when_membership_is_removed():
    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)
    test_id = str(uuid4())

    async def run():
        own = await open_simulation_socket(owner, org, test_id)
        removed = await open_simulation_socket(member, org, test_id)
        try:
            before = await publish_simulation_update(org, test_id, 2)
            assert await own.receive_json_from(timeout=10) == before
            assert await removed.receive_json_from(timeout=10) == before

            await sync_to_async(remove_member)(owner, member)
            events = await outputs(removed)
            assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
            # The organization's remaining member is the positive control.
            after = await publish_simulation_update(org, test_id, 1)
            assert await own.receive_json_from(timeout=10) == after
        finally:
            await disconnect(own, removed)

    asyncio.run(run())


def test_simulation_socket_rechecks_membership_after_the_default_interval(
    monkeypatch, membership_clock
):
    monkeypatch.setattr("sockets.simulation_consumer.time", membership_clock.module)
    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)
    test_id = str(uuid4())

    async def run():
        own = await open_simulation_socket(owner, org, test_id)
        socket = await open_simulation_socket(member, org, test_id)
        try:
            await sync_to_async(deactivate_membership_rows)(member, org)
            membership_clock.advance(9.5)
            cached = await publish_simulation_update(org, test_id, 2)
            assert await socket.receive_json_from(timeout=10) == cached
            assert await own.receive_json_from(timeout=10) == cached

            membership_clock.advance(0.5)
            after = await publish_simulation_update(org, test_id, 2)
            assert await own.receive_json_from(timeout=10) == after
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
        finally:
            await disconnect(own, socket)

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["membership-kept", "membership-removed"])
def test_graph_socket_answers_nothing_until_a_failed_check_succeeds(outcome):
    from unittest.mock import patch

    from django.db import OperationalError

    from sockets.org_scope import organization_membership_is_active
    from tracer.models.project import Project
    from tracer.socket import GraphDataConsumer

    org, owner, workspace, _ = create_organization()
    member = create_member(org, workspace)
    # The graph socket answers only for a project the member may open.
    project = Project.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        name=f"Synthetic graph project {uuid4().hex}",
        trace_type="observe",
        user=owner,
    )
    database = {"available": True}

    def membership_check(user_id, organization_id):
        if not database["available"]:
            raise OperationalError("synthetic database outage")
        return organization_membership_is_active(user_id, organization_id)

    async def answer_with_metrics(self):
        # Stands in for the chart queries.
        await self.send_json({"type": "metrics", "project": self.project_id})

    async def run():
        socket = WebsocketCommunicator(
            GraphDataConsumer.as_asgi(), f"/ws/graphs/?organization_id={org.pk}"
        )
        socket.scope["user"] = member
        connected, code = await socket.connect(timeout=10)
        assert connected, code
        try:
            project_id = str(project.id)
            database["available"] = False
            await notify_membership_changed(member, org)
            assert await socket.receive_nothing(timeout=0.5)
            await socket.send_json_to({"projectId": project_id, "graph": "charts"})
            assert frames(await outputs(socket, settle=0.5)) == []

            if outcome == "membership-removed":
                await sync_to_async(deactivate_membership_rows)(member, org)
            database["available"] = True
            await socket.send_json_to({"projectId": project_id, "graph": "charts"})
            events = await outputs(socket, settle=0.5)
            if outcome == "membership-removed":
                assert (frames(events), closed(events)) == ([], [MEMBERSHIP_CLOSE_CODE])
            else:
                assert (frames(events), closed(events)) == (
                    [{"type": "metrics", "project": project_id}],
                    [],
                )
        finally:
            await socket.disconnect()

    with (
        patch(
            "sockets.membership.organization_membership_is_active",
            side_effect=membership_check,
        ),
        patch.object(GraphDataConsumer, "send_metrics_data", answer_with_metrics),
    ):
        asyncio.run(run())
