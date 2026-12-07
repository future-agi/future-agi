"""An invitation link lasts INVITE_VALIDITY_DAYS, as the invite email says.
Password-reset and activation tokens keep Django's own window."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.tokens import (
    PasswordResetTokenGenerator,
    default_token_generator,
)
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

from accounts.models import User
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.utils import build_invite_accept_link
from accounts.views.signup import account_activation_token
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level

ACCEPT_BODY = {"new_password": "SecurePass123!", "repeat_password": "SecurePass123!"}
LINK_REFUSED = "Invitation link is invalid or has expired."
INVITE_CANCELLED = "This invitation has been cancelled or expired."


def _minted_days_ago(days):
    """Tokens made inside this block carry a timestamp ``days`` before now."""
    then = datetime.now() - timedelta(days=days)
    return patch.object(PasswordResetTokenGenerator, "_now", return_value=then)


def _invite(invitee, days_ago, invite_status=InviteStatus.PENDING):
    invite = OrganizationInvite.objects.create(
        organization=invitee.organization,
        target_email=invitee.email,
        level=Level.MEMBER,
        invited_by=invitee.invited_by,
        status=invite_status,
    )
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        created_at=timezone.now() - timedelta(days=days_ago)
    )
    return invite


def _accept_url(account, token):
    uid = urlsafe_base64_encode(force_bytes(account.pk))
    return f"/accounts/accept-invitation/{uid}/{token}/"


@pytest.fixture
def invitee(user):
    """An account ``user`` invited that has not accepted yet."""
    return User.objects.create_user(
        email="window-invitee@futureagi.com",
        password="testpassword123",
        name="Window Invitee",
        is_active=False,
        organization=user.organization,
        invited_by=user,
    )


@pytest.mark.integration
@pytest.mark.api
class TestInviteLinkWindow:
    def test_link_sent_5_days_ago_opens_the_set_password_page(
        self, api_client, invitee
    ):
        _invite(invitee, days_ago=5)
        with _minted_days_ago(5):
            link = build_invite_accept_link(invitee)
        uid, token = link.rsplit("/", 2)[-2:]

        response = api_client.get(f"/accounts/accept-invitation/{uid}/{token}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["valid"] is True
        assert response.json()["email"] == invitee.email

    def test_link_sent_5_days_ago_sets_the_password(self, api_client, invitee):
        # Made the way every invite link was made before: links already in
        # inboxes keep working.
        invite = _invite(invitee, days_ago=5)
        with _minted_days_ago(5):
            token = default_token_generator.make_token(invitee)

        response = api_client.post(
            _accept_url(invitee, token), ACCEPT_BODY, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["access"]
        invitee.refresh_from_db()
        assert invitee.is_active is True
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED

    def test_link_past_the_invite_window_is_refused(self, api_client, invitee):
        # First email outside the window; the resend that refreshed the
        # invite is still inside it.
        _invite(invitee, days_ago=INVITE_VALIDITY_DAYS - 1)
        with _minted_days_ago(INVITE_VALIDITY_DAYS + 1):
            stale = default_token_generator.make_token(invitee)
        with _minted_days_ago(INVITE_VALIDITY_DAYS - 1):
            resent = default_token_generator.make_token(invitee)

        stale_get = api_client.get(_accept_url(invitee, stale))
        stale_post = api_client.post(
            _accept_url(invitee, stale), ACCEPT_BODY, format="json"
        )
        resent_get = api_client.get(_accept_url(invitee, resent))

        assert stale_get.status_code == status.HTTP_400_BAD_REQUEST
        assert stale_get.json()["message"] == LINK_REFUSED
        assert stale_post.status_code == status.HTTP_400_BAD_REQUEST
        assert stale_post.json()["message"] == LINK_REFUSED
        invitee.refresh_from_db()
        assert invitee.is_active is False
        assert resent_get.status_code == status.HTTP_200_OK

    def test_cancelled_invite_is_refused_inside_the_window(self, api_client, invitee):
        _invite(invitee, days_ago=5, invite_status=InviteStatus.CANCELLED)
        with _minted_days_ago(5):
            token = default_token_generator.make_token(invitee)

        get = api_client.get(_accept_url(invitee, token))
        post = api_client.post(_accept_url(invitee, token), ACCEPT_BODY, format="json")

        assert get.status_code == status.HTTP_400_BAD_REQUEST
        assert get.json()["message"] == INVITE_CANCELLED
        assert post.status_code == status.HTTP_400_BAD_REQUEST
        assert post.json()["message"] == INVITE_CANCELLED
        invitee.refresh_from_db()
        assert invitee.is_active is False

    def test_reset_and_activation_tokens_keep_their_window(self, invitee):
        from accounts.invite_tokens import invite_token_generator

        with _minted_days_ago(2):
            recent_reset = default_token_generator.make_token(invitee)
            recent_activation = account_activation_token.make_token(invitee)
        with _minted_days_ago(5):
            old_reset = default_token_generator.make_token(invitee)
            old_activation = account_activation_token.make_token(invitee)

        assert default_token_generator.check_token(invitee, recent_reset)
        assert account_activation_token.check_token(invitee, recent_activation)
        assert not default_token_generator.check_token(invitee, old_reset)
        assert not account_activation_token.check_token(invitee, old_activation)
        # The same 5-day-old token still opens an invite.
        assert invite_token_generator.check_token(invitee, old_reset)
