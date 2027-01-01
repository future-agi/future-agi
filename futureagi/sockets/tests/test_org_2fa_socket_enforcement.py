"""WebSocket enforcement for organization-required two-factor authentication."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.middleware.require_2fa import evaluate_org_2fa_policy
from sockets.membership import MembershipSocketGuard
from sockets.org_scope import (
    ORG_2FA_CLOSE_CODE,
    ORG_2FA_CLOSE_REASON,
    refuse_org_2fa_socket,
)
from sockets.workspace_access import ORG_2FA_REQUIRED, WorkspaceAccessGate


@pytest.mark.asyncio
async def test_connect_refuses_unenrolled_member_after_grace():
    consumer = SimpleNamespace(
        scope={"user": object(), "path": "/ws/test/"},
        _membership=SimpleNamespace(closed=False),
        accept=AsyncMock(),
        base_send=AsyncMock(),
    )
    with patch(
        "sockets.org_scope.check_socket_org_2fa", new=AsyncMock(return_value=False)
    ):
        assert await refuse_org_2fa_socket(consumer, "org-id") is True
    assert consumer._membership.closed is True
    consumer.accept.assert_awaited_once_with()
    consumer.base_send.assert_awaited_once_with(
        {
            "type": "websocket.close",
            "code": ORG_2FA_CLOSE_CODE,
            "reason": ORG_2FA_CLOSE_REASON,
        }
    )


@pytest.mark.asyncio
async def test_connect_check_error_closes_retryably_without_caching_allowance():
    consumer = SimpleNamespace(
        scope={"user": object(), "path": "/ws/test/"},
        accept=AsyncMock(),
        close=AsyncMock(),
    )
    consumer._membership = MembershipSocketGuard(consumer)
    with patch(
        "sockets.org_scope.check_socket_org_2fa",
        new=AsyncMock(side_effect=RuntimeError("synthetic lookup failure")),
    ):
        assert await refuse_org_2fa_socket(consumer, "org-id") is True
    assert consumer._membership.closed is True
    assert consumer._membership._org_2fa_allowed is None
    consumer.accept.assert_awaited_once_with()
    consumer.close.assert_awaited_once_with(code=1011)


@pytest.mark.asyncio
async def test_membership_guard_rechecks_and_closes_with_policy_reason():
    consumer = SimpleNamespace(
        organization_id="org-id",
        user=SimpleNamespace(id="user-id"),
        scope={},
        close=AsyncMock(),
    )
    guard = MembershipSocketGuard(consumer)
    with (
        patch(
            "sockets.membership.organization_membership_is_active",
            return_value=True,
        ),
        patch(
            "sockets.membership.check_socket_org_2fa",
            new=AsyncMock(return_value=False),
        ),
    ):
        assert await guard.ensure_member(fresh=True) is False
    consumer.close.assert_awaited_once_with(
        code=ORG_2FA_CLOSE_CODE, reason=ORG_2FA_CLOSE_REASON
    )


@pytest.mark.asyncio
async def test_workspace_access_gate_reports_two_factor_refusal():
    workspace = SimpleNamespace(organization_id="org-id", id="workspace-id")
    user = MagicMock()
    user.can_access_workspace.return_value = True
    gate = WorkspaceAccessGate(user=user, workspace_id="workspace-id")
    with (
        patch.object(gate, "fetch_workspace", new=AsyncMock(return_value=workspace)),
        patch(
            "sockets.workspace_access.check_socket_org_2fa",
            new=AsyncMock(return_value=False),
        ),
    ):
        result = await gate.resolve(require_write=False)
    assert result.ok is False
    assert result.reason == ORG_2FA_REQUIRED


def _organization(*, expired):
    return SimpleNamespace(
        require_2fa=True,
        require_2fa_enforced_at=timezone.now() - timedelta(days=10 if expired else 1),
        require_2fa_grace_period_days=7,
    )


@pytest.mark.asyncio
async def test_org_2fa_cache_age_survives_traffic_until_real_read_expires():
    class Clock:
        now = 0.0

    clock = Clock()
    consumer = SimpleNamespace(
        organization_id="org-id",
        user=SimpleNamespace(id="user-id"),
        scope={},
        close=AsyncMock(),
    )
    guard = MembershipSocketGuard(consumer)
    guard.set_template(uuid4())
    check = AsyncMock(side_effect=[True, False])
    with (
        patch(
            "sockets.membership.template_workspace_access",
            new=AsyncMock(return_value=True),
        ),
        patch("sockets.membership.time", SimpleNamespace(monotonic=lambda: clock.now)),
        patch(
            "sockets.membership.organization_membership_is_active",
            return_value=True,
        ),
        patch("sockets.membership.check_socket_org_2fa", new=check),
    ):
        assert await guard.ensure_member(fresh=True) is True
        for _ in range(3):
            clock.now += 3
            assert await guard.ensure_member() is True
        clock.now += 3
        assert await guard.ensure_member() is False

    assert check.await_count == 2
    consumer.close.assert_awaited_once_with(
        code=ORG_2FA_CLOSE_CODE, reason=ORG_2FA_CLOSE_REASON
    )


def test_policy_denies_after_grace_and_allows_during_grace():
    user = SimpleNamespace(is_authenticated=True)
    assert evaluate_org_2fa_policy(
        user, _organization(expired=True), has_2fa=False
    ) == ("deny", None)
    decision, grace_end = evaluate_org_2fa_policy(
        user, _organization(expired=False), has_2fa=False
    )
    assert decision == "grace"
    assert grace_end is not None
