"""Tests that an unavailable membership read forces a fresh read before answering."""

from __future__ import annotations

import asyncio
import types
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from django.db import OperationalError

from sockets.membership import (
    DEFAULT_REVALIDATE_SECONDS,
    TEMPLATE_REVALIDATE_SECONDS,
    MembershipSocketGuard,
)
from sockets.tests.test_membership_revalidation import (  # noqa: F401 - fixture
    FakeClock,
    create_member,
    create_organization,
    create_template,
    frames,
    open_direct_socket,
    process_channel_layer,
)
from sockets.tests.test_socket_check_outages import (
    Credential,
    membership_outage,
    receive_frames,
    until_failed_checks,
)


def test_unavailable_membership_read_marks_pending_and_forces_fresh_read():
    """A non-forced unavailable read sets revalidation_pending so cached reuse is skipped."""
    org_id = uuid4()
    user_id = uuid4()
    consumer = types.SimpleNamespace(
        organization_id=org_id,
        user=types.SimpleNamespace(id=user_id),
        scope={"auth_scope": types.SimpleNamespace(org_id=org_id)},
        close=AsyncMock(),
    )
    guard = MembershipSocketGuard(consumer)
    guard.mark_validated()
    guard.set_template(uuid4())

    async def failing_template_access(*_args, **_kwargs):
        raise OperationalError("database unavailable")

    read_calls = 0

    def active_membership(uid, oid):
        nonlocal read_calls
        read_calls += 1
        return True

    async def run():
        with patch(
            "sockets.membership.template_workspace_access",
            side_effect=failing_template_access,
        ):
            assert await guard.ensure_member() is False

        assert guard.revalidation_pending is True

        # Even when template_id is cleared (where a SAML socket would otherwise
        # reuse validation), ensure_member must perform a fresh membership read.
        guard.set_template(None)
        with patch(
            "sockets.membership.organization_membership_is_active",
            side_effect=active_membership,
        ):
            assert await guard.ensure_member() is True

        assert read_calls == 1
        assert guard.revalidation_pending is False

    asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_subscribe_after_unavailable_membership_read_waits_for_fresh_read():
    """A subscribe kept after an unavailable read is answered only after a fresh read succeeds."""
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    target = create_template(org, workspace)
    database, membership = membership_outage()
    clock = FakeClock()

    async def run():
        socket = await open_direct_socket(member, org, saml=False)
        try:
            # Advance past the normal interval so the next non-forced check hits DB.
            clock.advance(DEFAULT_REVALIDATE_SECONDS + 1)
            database["available"] = False

            # First subscribe encounters an unavailable membership read and is kept.
            await socket.send_json_to({"type": "subscribe", "uuid": target})
            await until_failed_checks(database, 1)
            assert await socket.receive_nothing(timeout=0.2)

            # Still inside the reuse window (clock unchanged): another frame must
            # trigger a fresh membership read rather than reusing a cached result.
            await socket.send_json_to({"type": "ping"})
            await until_failed_checks(database, 2)
            assert await socket.receive_nothing(timeout=0.2)

            # Once membership reads recover (still inside the reuse window), a
            # fresh read succeeds and the kept subscribe frame is answered.
            database["available"] = True
            await socket.send_json_to({"type": "ping"})
            confirmed, pong = frames(await receive_frames(socket, 2))
            assert confirmed == {
                "type": "subscription_confirmed",
                "uuid": target,
                "current_subscription": f"ws2.{org.pk}.{target}",
            }
            assert pong == {"type": "pong"}
        finally:
            await socket.disconnect()

    with (
        patch("sockets.membership.time", clock.module),
        patch("sockets.consumer.time", clock.module),
        membership,
    ):
        asyncio.run(run())


@pytest.mark.django_db(transaction=True)
def test_saml_subscribe_after_unavailable_read_waits_for_fresh_read():
    """A SAML socket with an unavailable template check must re-read before answering."""
    org, _, workspace, _ = create_organization()
    member = create_member(org, workspace)
    target_a = create_template(org, workspace)
    target_b = create_template(org, workspace)
    credential = Credential()
    clock = FakeClock()
    state = {"available": True, "failed": 0}

    from sockets.template_scope import template_workspace_access as real_access

    async def guarded_access(user_id, organization_id, template_id):
        if not state["available"]:
            state["failed"] += 1
            raise OperationalError("database unavailable")
        return await real_access(user_id, organization_id, template_id)

    async def run():
        socket = await open_direct_socket(member, org, saml=True)
        try:
            await socket.send_json_to({"type": "subscribe", "uuid": target_a})
            (initial,) = frames(await receive_frames(socket, 1))
            assert initial["type"] == "subscription_confirmed"

            clock.advance(TEMPLATE_REVALIDATE_SECONDS + 1)
            state["available"] = False

            await socket.send_json_to({"type": "subscribe", "uuid": target_b})
            assert await socket.receive_nothing(timeout=0.2)
            assert state["failed"] >= 1

            # Still inside the reuse window: another frame must retry the read.
            failed_before = state["failed"]
            await socket.send_json_to({"type": "ping"})
            assert await socket.receive_nothing(timeout=0.2)
            assert state["failed"] > failed_before

            # Once reads recover, the kept subscribe is answered on a fresh read.
            state["available"] = True
            await socket.send_json_to({"type": "ping"})
            confirmed, pong = frames(await receive_frames(socket, 2))
            assert confirmed == {
                "type": "subscription_confirmed",
                "uuid": target_b,
                "current_subscription": f"ws2.{org.pk}.{target_b}",
            }
            assert pong == {"type": "pong"}
        finally:
            await socket.disconnect()

    with (
        credential.patch(),
        patch("sockets.membership.time", clock.module),
        patch("sockets.consumer.time", clock.module),
        patch("sockets.membership.template_workspace_access", guarded_access),
    ):
        asyncio.run(run())
