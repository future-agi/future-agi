"""An invitation link lasts INVITE_VALIDITY_DAYS, as the invite email says.
Password-reset and activation tokens keep Django's own window."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.hashers import check_password
from django.contrib.auth.tokens import (
    PasswordResetTokenGenerator,
    default_token_generator,
)
from django.core.cache import cache
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

from accounts.authentication import decrypt_message
from accounts.models import User
from accounts.models.auth_token import AuthToken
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

    def test_an_issued_reset_link_keeps_its_two_day_window(self, api_client, user):
        cache.delete_many(["rate_limit_127.0.0.1", "rate_limit_requests_127.0.0.1"])
        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch("accounts.views.signup.track_mixpanel_event"),
            patch("accounts.services.password_reset.email_helper") as mail,
        ):
            issued = api_client.post(
                "/accounts/password-reset-initiate/",
                {"email": user.email},
                format="json",
            )
        assert issued.status_code == status.HTTP_200_OK, issued.content
        sent = mail.call_args[0][2]
        url = f"/accounts/password-reset-confirm/{sent['uid']}/{sent['token']}/"
        reset_row_id = decrypt_message(sent["token"])["id"]

        # Past the 60-minute reset window, though still inside an invite's window.
        AuthToken.objects.filter(id=reset_row_id).update(
            last_used_at=timezone.now() - timedelta(minutes=61)
        )
        late = api_client.post(url, ACCEPT_BODY, format="json")

        assert late.status_code == status.HTTP_403_FORBIDDEN, late.content
        assert late.json()["message"] == "Token has expired."
        assert AuthToken.objects.get(id=reset_row_id).is_active is True
        user.refresh_from_db()
        assert check_password("testpassword123", user.password)

        AuthToken.objects.filter(id=reset_row_id).update(
            last_used_at=timezone.now() - timedelta(minutes=59)
        )
        in_time = api_client.post(url, ACCEPT_BODY, format="json")

        assert in_time.status_code == status.HTTP_200_OK, in_time.content
        user.refresh_from_db()
        assert check_password(ACCEPT_BODY["new_password"], user.password)

    def test_an_activation_link_keeps_its_window(self, api_client, db):
        cache.clear()
        signup = User.objects.create_user(
            email="window-signup@futureagi.com",
            password="testpassword123",
            name="Window Signup",
            is_active=False,
        )
        uid = urlsafe_base64_encode(force_bytes(signup.pk))
        # Five days is past the activation window, though inside an invite's.
        with _minted_days_ago(5):
            expired = account_activation_token.make_token(signup)
        with _minted_days_ago(2):
            recent = account_activation_token.make_token(signup)

        late = api_client.get(f"/accounts/activate/{uid}/{expired}/")

        assert late.status_code == status.HTTP_400_BAD_REQUEST
        signup.refresh_from_db()
        assert signup.is_active is False

        in_time = api_client.get(f"/accounts/activate/{uid}/{recent}/")

        assert in_time.status_code == status.HTTP_200_OK
        signup.refresh_from_db()
        assert signup.is_active is True
