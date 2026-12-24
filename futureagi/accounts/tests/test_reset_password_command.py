"""Unit tests for manage.py reset_password active-state, revocation, and audit."""

from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models import User
from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.auth_token import AuthToken, AuthTokenType


def _seed_tokens(user, *, refresh_count=1, access_count=1):
    refresh_tokens = [
        AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=True,
        )
        for _ in range(refresh_count)
    ]
    access_tokens = [
        AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )
        for _ in range(access_count)
    ]
    return refresh_tokens, access_tokens


@pytest.mark.django_db
class TestResetPasswordCommand:
    def test_keeps_inactive_account_inactive_by_default_and_records_audit(
        self, organization
    ):
        user = User.objects.create_user(
            email="inactive-reset@example.com",
            password="Old-Password-123!",
            name="Inactive User",
            organization=organization,
            is_active=False,
        )
        refresh_tokens, access_tokens = _seed_tokens(
            user, refresh_count=2, access_count=1
        )
        out = StringIO()

        call_command(
            "reset_password",
            "--email",
            user.email,
            "--password",
            "New-Password-456!",
            stdout=out,
        )

        user.refresh_from_db()
        assert user.check_password("New-Password-456!")
        assert user.is_active is False

        for token in (*refresh_tokens, *access_tokens):
            token.refresh_from_db()
            assert token.is_active is False

        output = out.getvalue()
        assert "Account remains inactive" in output
        assert "2 refresh, 1 access tokens revoked" in output

        row = AuditLog.objects.filter(
            action=AuditAction.USER_PASSWORD_RESET,
            target_id=user.pk,
        ).latest("created_at")
        assert row.organization_id == organization.id
        assert row.scope == AuditScope.ORGANIZATION
        assert row.actor is None
        assert row.changes == {
            "password_reset": True,
            "reactivated": False,
            "refresh_tokens_revoked": 2,
            "access_tokens_revoked": 1,
        }
        assert row.metadata["source"] == "reset_password_cli"
        assert row.metadata["email"] == user.email

    def test_activate_flag_reactivates_inactive_account_and_audits(self, organization):
        user = User.objects.create_user(
            email="reactivate-reset@example.com",
            password="Old-Password-123!",
            name="Reactivate User",
            organization=organization,
            is_active=False,
        )
        out = StringIO()

        call_command(
            "reset_password",
            "--email",
            user.email,
            "--password",
            "New-Password-789!",
            "--activate",
            stdout=out,
        )

        user.refresh_from_db()
        assert user.check_password("New-Password-789!")
        assert user.is_active is True
        assert "Account reactivated (--activate)." in out.getvalue()

        row = AuditLog.objects.filter(
            action=AuditAction.USER_PASSWORD_RESET,
            target_id=user.pk,
        ).latest("created_at")
        assert row.changes["reactivated"] is True

    def test_active_user_revokes_all_tokens_and_reports_counts(self, organization):
        user = User.objects.create_user(
            email="active-reset@example.com",
            password="Old-Password-123!",
            name="Active User",
            organization=organization,
            is_active=True,
        )
        refresh_tokens, access_tokens = _seed_tokens(
            user, refresh_count=1, access_count=2
        )
        out = StringIO()

        call_command(
            "reset_password",
            "--email",
            user.email,
            "--password",
            "New-Password-999!",
            stdout=out,
        )

        user.refresh_from_db()
        assert user.is_active is True
        for token in (*refresh_tokens, *access_tokens):
            token.refresh_from_db()
            assert token.is_active is False

        output = out.getvalue()
        assert "Account remains inactive" not in output
        assert "Account reactivated" not in output
        assert "1 refresh, 2 access tokens revoked" in output

        row = AuditLog.objects.filter(
            action=AuditAction.USER_PASSWORD_RESET,
            target_id=user.pk,
        ).latest("created_at")
        assert row.changes == {
            "password_reset": True,
            "reactivated": False,
            "refresh_tokens_revoked": 1,
            "access_tokens_revoked": 2,
        }
