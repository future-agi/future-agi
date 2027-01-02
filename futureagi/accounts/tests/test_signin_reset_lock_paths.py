"""Regression tests for user-first no-key locking and token/challenge retirement
across reset_password, workspace invite resend, and invite-link password set."""

from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts.invite_tokens import invite_token_generator
from accounts.models import OrganizationInvite, User
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_invite import InviteStatus
from accounts.services.token_service import CredentialStateChanged, issue_tokens
from tfc.constants.levels import Level

RESEND_INVITE_URL = "/accounts/user/resend-invite/"
ACCEPT_INVITE_URL = "/accounts/accept-invitation/"


def _seed_prior_tokens(user):
    refresh = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.REFRESH.value,
        is_active=True,
    )
    access = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
    )
    return refresh, access


def _seed_prior_access_token(user):
    return AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
    )


def _has_no_key_user_lock(queries) -> bool:
    return any(
        "FOR NO KEY UPDATE" in q["sql"].upper() and "accounts_user" in q["sql"].lower()
        for q in queries
    )


@pytest.mark.django_db
class TestSigninResetLockPaths:
    def test_reset_password_command_locks_user_retires_all_tokens_and_refuses_stale_signin(
        self, organization
    ):
        user = User.objects.create_user(
            email="reset-cmd-lock@example.com",
            password="Old-Password-123!",
            name="Reset Cmd",
            organization=organization,
        )
        stale_snapshot = User.objects.get(pk=user.pk)
        refresh, access = _seed_prior_tokens(user)

        with (
            patch(
                "accounts.services.two_factor_challenge.invalidate_challenges"
            ) as mock_invalidate,
            CaptureQueriesContext(connection) as ctx,
        ):
            call_command(
                "reset_password",
                "--email",
                user.email,
                "--password",
                "New-Password-456!",
            )

        assert _has_no_key_user_lock(ctx.captured_queries)
        assert mock_invalidate.call_count >= 1
        refresh.refresh_from_db()
        access.refresh_from_db()
        assert refresh.is_active is False
        assert access.is_active is False

        with pytest.raises(CredentialStateChanged):
            issue_tokens(stale_snapshot, accept_invites=False)

    def test_resend_invite_with_workspace_locks_user_no_key_and_retires_prior_tokens(
        self, auth_client, organization, workspace, user
    ):
        invitee = User.objects.create_user(
            email="inactive-resend-lock@example.com",
            password="Initial-Password-123!",
            name="Inactive Invitee",
            organization=organization,
            invited_by=user,
            is_active=False,
        )
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=invitee.email,
            invited_by=user,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        stale_snapshot = User.objects.get(pk=invitee.pk)
        access = _seed_prior_access_token(invitee)

        with (
            patch("accounts.views.workspace_management.email_helper"),
            patch(
                "accounts.services.two_factor_challenge.invalidate_challenges"
            ) as mock_invalidate,
            CaptureQueriesContext(connection) as ctx,
        ):
            resp = auth_client.post(
                RESEND_INVITE_URL,
                {"user_id": str(invitee.id)},
                format="json",
            )

        assert resp.status_code == 200
        assert _has_no_key_user_lock(ctx.captured_queries)
        assert mock_invalidate.call_count >= 1
        access.refresh_from_db()
        assert access.is_active is False

        with pytest.raises(CredentialStateChanged):
            issue_tokens(stale_snapshot, accept_invites=False)

    def test_invite_link_password_set_locks_user_no_key_and_retires_prior_access_and_refresh(
        self, api_client, organization, workspace, user
    ):
        invitee = User.objects.create_user(
            email="invite-link-lock@example.com",
            password="Temp-Password-123!",
            name="Invite Link User",
            organization=organization,
            invited_by=user,
            is_active=False,
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=invitee.email,
            invited_by=user,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        stale_snapshot = User.objects.get(pk=invitee.pk)
        old_access = _seed_prior_access_token(invitee)

        token = f"offer-{invite_token_generator.for_offer(invite).make_token(invitee)}"
        uidb64 = urlsafe_base64_encode(force_bytes(invitee.pk))

        with (
            patch("accounts.views.signup.invalidate_challenges") as mock_invalidate,
            CaptureQueriesContext(connection) as ctx,
        ):
            resp = api_client.post(
                f"{ACCEPT_INVITE_URL}{uidb64}/{token}/",
                {
                    "new_password": "Brand-New-Password-789!",
                    "repeat_password": "Brand-New-Password-789!",
                },
                format="json",
            )

        assert resp.status_code == 200, getattr(resp, "data", resp.content)
        assert _has_no_key_user_lock(ctx.captured_queries)
        assert mock_invalidate.call_count >= 1

        old_access.refresh_from_db()
        assert old_access.is_active is False
        assert (
            AuthToken.objects.filter(
                user=invitee, is_active=True, auth_type=AuthTokenType.ACCESS.value
            ).count()
            == 1
        )

        with pytest.raises(CredentialStateChanged):
            issue_tokens(stale_snapshot, accept_invites=False)
