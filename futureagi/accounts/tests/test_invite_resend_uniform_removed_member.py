"""Verify workspace-admin invite resends return uniform responses for removed members."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from accounts.views import rbac_views
from tfc.constants.levels import Level

pytestmark = pytest.mark.unit


def _make_invite(*, target_email: str, is_removed: bool):
    invite = SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        target_email=target_email,
        level=Level.MEMBER,
        accepted_by_id=None,
        refresh_expiration=MagicMock(),
        is_for_removed_membership=MagicMock(return_value=is_removed),
    )
    return invite


def _call_resend(*, actor_level: int, invite, recipient):
    organization = SimpleNamespace(id=uuid.uuid4(), name="Acme")
    actor = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        user=actor,
        validated_data={"invite_id": invite.id},
    )
    actor_membership = SimpleNamespace(level_or_legacy=actor_level)
    org_membership = SimpleNamespace(deleted=True) if recipient is not None else None

    invite_qs = SimpleNamespace(
        filter=lambda **kw: SimpleNamespace(first=lambda: invite)
    )
    user_qs = SimpleNamespace(
        filter=lambda **kw: SimpleNamespace(first=lambda: recipient)
    )
    membership_qs = SimpleNamespace(
        filter=lambda **kw: SimpleNamespace(
            order_by=lambda *a: SimpleNamespace(first=lambda: org_membership)
        )
    )

    cancel_mock = MagicMock()
    send_email_mock = MagicMock()
    audit_mock = MagicMock()

    with (
        patch.object(rbac_views, "resolve_org", return_value=organization),
        patch.object(rbac_views.OrganizationInvite.objects, "get", return_value=invite),
        patch.object(
            rbac_views.OrganizationInvite.objects,
            "select_for_update",
            return_value=invite_qs,
        ),
        patch.object(rbac_views.OrganizationInvite, "cancel_pending_for", cancel_mock),
        patch.object(rbac_views, "get_org_membership", return_value=actor_membership),
        patch.object(rbac_views, "_actor_manages_invite_workspaces", return_value=True),
        patch.object(rbac_views, "check_pending_invite_grant"),
        patch.object(rbac_views, "invite_workspace_levels", return_value=[]),
        patch.object(rbac_views, "resolve_invite_account", return_value=recipient),
        patch.object(rbac_views.transaction, "atomic", return_value=nullcontext()),
        patch.object(
            rbac_views.User.objects, "select_for_update", return_value=user_qs
        ),
        patch.object(
            rbac_views.OrganizationMembership.all_objects,
            "select_for_update",
            return_value=membership_qs,
        ),
        patch.object(rbac_views, "send_invite_email", send_email_mock),
        patch.object(rbac_views, "log_audit", audit_mock),
    ):
        post_fn = rbac_views.InviteResendAPIView.post.__wrapped__
        response = post_fn(rbac_views.InviteResendAPIView(), request)

    return response, organization, cancel_mock, send_email_mock, audit_mock


def test_workspace_admin_resend_uniform_for_removed_member_and_new_address():
    removed_recipient = SimpleNamespace(pk=uuid.uuid4(), is_deactivated=False)
    removed_invite = _make_invite(target_email="removed@example.test", is_removed=True)
    new_invite = _make_invite(target_email="new@example.test", is_removed=False)

    removed_resp, org, cancel_removed, email_removed, audit_removed = _call_resend(
        actor_level=Level.MEMBER,
        invite=removed_invite,
        recipient=removed_recipient,
    )
    new_resp, _org2, cancel_new, email_new, audit_new = _call_resend(
        actor_level=Level.MEMBER,
        invite=new_invite,
        recipient=None,
    )

    assert removed_resp.status_code == 200
    assert new_resp.status_code == 200
    assert removed_resp.data == new_resp.data

    cancel_removed.assert_called_once_with(removed_recipient, org)
    email_removed.assert_not_called()
    removed_invite.refresh_expiration.assert_not_called()
    audit_removed.assert_not_called()

    cancel_new.assert_not_called()
    email_new.assert_called_once()
    new_invite.refresh_expiration.assert_called_once()
    audit_new.assert_called_once()


def test_org_admin_resend_still_returns_403_for_removed_member():
    removed_recipient = SimpleNamespace(pk=uuid.uuid4(), is_deactivated=False)
    removed_invite = _make_invite(target_email="removed@example.test", is_removed=True)

    resp, org, cancel_mock, email_mock, audit_mock = _call_resend(
        actor_level=Level.ADMIN,
        invite=removed_invite,
        recipient=removed_recipient,
    )

    assert resp.status_code == 403
    cancel_mock.assert_called_once_with(removed_recipient, org)
    email_mock.assert_not_called()
    removed_invite.refresh_expiration.assert_not_called()
    audit_mock.assert_not_called()
