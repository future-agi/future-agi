"""Wave 9 Security Red-Team regression suite (Future AGI backend + host hardening)."""

import os
import stat
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tfc.constants.levels import Level


def test_cors_never_combines_wildcard_with_credentials_and_sets_security_headers():
    """SEC-FA-01: Wildcard CORS must never ship with CORS_ALLOW_CREDENTIALS=True."""
    from tfc.settings import settings as app_settings

    if getattr(app_settings, "CORS_ALLOW_ALL_ORIGINS", False):
        assert getattr(app_settings, "CORS_ALLOW_CREDENTIALS", True) is False
    assert getattr(app_settings, "SECURE_CONTENT_TYPE_NOSNIFF", False) is True
    assert getattr(app_settings, "X_FRAME_OPTIONS", "") == "DENY"
    assert getattr(app_settings, "SECURE_REFERRER_POLICY", "")


def test_strict_workspace_admin_blocks_stale_org_role_text_seats():
    """SEC-FA-04b: A workspace seat carrying stale org-role text ('Owner'/'Admin')
    must NOT be granted Workspace Admin privileges in integrations, dataset_audit,
    webhooks notices, or webhooks permissions."""
    from accounts.models.workspace import seat_admits_workspace_admin

    stale_org_text_seat = SimpleNamespace(
        role="Owner",
        level=Level.WORKSPACE_ADMIN,
        level_or_legacy=Level.WORKSPACE_ADMIN,
        effective_level=Level.WORKSPACE_ADMIN,
    )
    valid_wa_seat = SimpleNamespace(
        role="Workspace Admin",
        level=Level.WORKSPACE_ADMIN,
        level_or_legacy=Level.WORKSPACE_ADMIN,
        effective_level=Level.WORKSPACE_ADMIN,
    )
    assert seat_admits_workspace_admin(stale_org_text_seat) is False
    assert seat_admits_workspace_admin(valid_wa_seat) is True

    # Integrations permission check
    from integrations.permissions import can_manage_integrations

    org = SimpleNamespace(id="org-1")
    ws = SimpleNamespace(id="ws-1", organization_id="org-1")
    member_user = MagicMock()
    member_user.is_authenticated = True
    member_user.is_active = True
    member_user.get_membership_level.return_value = Level.MEMBER

    with patch("accounts.models.workspace.WorkspaceMembership") as mock_wm:
        mock_wm.no_workspace_objects.filter.return_value.first.return_value = (
            stale_org_text_seat
        )
        assert can_manage_integrations(member_user, org, ws) is False

        mock_wm.no_workspace_objects.filter.return_value.first.return_value = (
            valid_wa_seat
        )
        assert can_manage_integrations(member_user, org, ws) is True

    # Webhooks workspace_level_of cap
    from webhooks.permissions import workspace_level_of

    with (
        patch("accounts.models.workspace.Workspace") as mock_ws,
        patch("accounts.models.workspace.WorkspaceMembership") as mock_wm2,
    ):
        mock_ws.no_workspace_objects.filter.return_value.exists.return_value = True
        mock_wm2.no_workspace_objects.filter.return_value.first.return_value = (
            stale_org_text_seat
        )
        assert workspace_level_of("u-1", "org-1", "ws-1", Level.MEMBER) == Level.MEMBER

        mock_wm2.no_workspace_objects.filter.return_value.first.return_value = (
            valid_wa_seat
        )
        assert (
            workspace_level_of("u-1", "org-1", "ws-1", Level.MEMBER)
            == Level.WORKSPACE_ADMIN
        )

    # Dataset audit permission helper & webhooks notices also use seat_admits_workspace_admin
    import inspect
    from model_hub.views import dataset_audit
    from webhooks import notices

    assert "seat_admits_workspace_admin" in inspect.getsource(dataset_audit)
    assert "seat_admits_workspace_admin" in inspect.getsource(notices)


def test_resend_invite_blocks_admin_renewing_owner_invite():
    """SEC-FA-04a: Legacy ResendInviteAPIView must check _actor_outranks_invitee."""
    from accounts.views.rbac_views import _actor_outranks_invitee
    from accounts.views.workspace_management import ResendInviteAPIView
    import inspect

    src = inspect.getsource(ResendInviteAPIView.post)
    assert "_actor_outranks_invitee" in src

    owner_invite = SimpleNamespace(
        role="Owner",
        level=Level.OWNER,
        workspace_id=None,
        organization_id="org-1",
        target_email="owner@example.com",
    )
    admin_invite = SimpleNamespace(
        role="Admin",
        level=Level.ADMIN,
        workspace_id=None,
        organization_id="org-1",
        target_email="peer-admin@example.com",
    )
    member_invite = SimpleNamespace(
        role="Member",
        level=Level.MEMBER,
        workspace_id=None,
        organization_id="org-1",
        target_email="member@example.com",
    )
    org = SimpleNamespace(id="org-1")
    with patch("accounts.views.rbac_views.User") as mock_user:
        mock_user.objects.filter.return_value.first.return_value = None
        assert _actor_outranks_invitee(Level.ADMIN, owner_invite, org) is False
        assert _actor_outranks_invitee(Level.ADMIN, admin_invite, org) is False
        assert _actor_outranks_invitee(Level.ADMIN, member_invite, org) is True
        assert _actor_outranks_invitee(Level.OWNER, owner_invite, org) is True


def test_sandbox_host_apparmor_check_fails_closed_when_unreadable():
    """SEC-FA-06: sandbox_unenforced_profile must not silently pass when policy dir is unreadable."""
    repo_root = Path(__file__).resolve().parents[3]
    script = repo_root / "bin" / "lib" / "sandbox-host.sh"
    assert script.is_file()

    with tempfile.TemporaryDirectory() as tmp:
        locked = Path(tmp) / "profiles"
        locked.mkdir()
        os.chmod(locked, 0o000)
        try:
            cmd = (
                f'source "{script}"; '
                'uname() { echo Linux; }; '
                'sandbox_apparmor_profile() { echo fa-code-executor; }; '
                f'SANDBOX_APPARMOR_POLICY="{locked}" sandbox_unenforced_profile'
            )
            res = subprocess.run(
                ["bash", "-c", cmd], capture_output=True, text=True, check=True
            )
            assert "fa-code-executor unreadable" in res.stdout
        finally:
            os.chmod(locked, stat.S_IRWXU)
