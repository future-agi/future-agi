"""auth_time on session host assertions: stamped only by an interactive credential check, in the
same sid, by the server clock; never by any other path."""

import json
import time
from datetime import timedelta
from unittest.mock import patch

import pyotp
import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.omega_session import HostAssertionSigner
from accounts.services.token_service import issue_sos_tokens, issue_tokens
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.services.two_factor_challenge import create_challenge
from accounts.tests.test_omega_session_exchange import ExchangeFixture


def _access(user, **extra):
    token = AuthToken.no_workspace_objects.create(
        user=user, auth_type="access", is_active=True, last_used_at=timezone.now(), **extra
    )
    bearer = generate_encrypted_message({"id": str(token.pk), "user_id": str(user.pk)})
    return token, bearer


def _reload(token):
    return AuthToken.no_workspace_objects.get(pk=token.pk)


class TestAssertionClaim(ExchangeFixture):
    def test_a_session_never_checked_here_carries_no_auth_time(self):
        claims = self.claims(self.exchange())
        assert "auth_time" not in claims

    def test_an_interactive_check_is_carried_in_whole_seconds_with_session_and_sid(self):
        checked = timezone.now() - timedelta(seconds=90)
        AuthToken.no_workspace_objects.filter(pk=self.token.pk).update(
            interactive_auth_at=checked
        )
        claims = self.claims(self.exchange())
        assert claims["auth_time"] == int(checked.timestamp())
        assert type(claims["auth_time"]) is int
        assert claims["auth_method"] == "session" and claims["sid"] == str(self.token.pk)
        assert claims["auth_time"] <= claims["iat"]

    def test_auth_time_is_never_later_than_iat(self):
        AuthToken.no_workspace_objects.filter(pk=self.token.pk).update(
            interactive_auth_at=timezone.now() + timedelta(hours=1)
        )
        claims = self.claims(self.exchange())
        assert claims["auth_time"] <= claims["iat"]

    def test_an_api_key_assertion_never_carries_auth_time(self):
        signer = HostAssertionSigner.from_environment()
        kwargs = dict(
            subject=str(self.user.pk),
            organization_id=str(self.organization.pk),
            workspace_id=str(self.workspace.pk),
            role="member",
            audience="omega-squad",
            auth_method="api_key",
            credential_id=str(self.token.pk),
        )
        with pytest.raises(ValueError):
            signer.issue(auth_time=int(time.time()), **kwargs)
        # and without one, the claim set has none
        issued = signer.issue(**kwargs)
        from accounts.tests.test_omega_session_signing import (
            assertion_parts,
            decode_segment,
        )

        claims = json.loads(decode_segment(assertion_parts(issued)[1]))
        assert "auth_time" not in claims

    def test_a_client_value_never_sets_auth_time(self):
        for body in (
            {"audience": "omega-squad", "auth_time": 1},
            {"audience": "omega-squad", "interactive_auth_at": "2026-01-01T00:00:00Z"},
        ):
            assert self.exchange(body).status_code == 400
        assert _reload(self.token).interactive_auth_at is None

    def test_minting_and_batching_keys_never_advance_it(self):
        old = timezone.now() - timedelta(hours=2)
        AuthToken.no_workspace_objects.filter(pk=self.token.pk).update(
            interactive_auth_at=old
        )
        for body in (None, {"audience": "omega-squad", "count": 5}):
            self.exchange(body)
        assert _reload(self.token).interactive_auth_at == old

    def test_a_role_or_workspace_switch_never_advances_it(self):
        old = timezone.now() - timedelta(hours=2)
        AuthToken.no_workspace_objects.filter(pk=self.token.pk).update(
            interactive_auth_at=old
        )
        other = type(self.workspace).no_workspace_objects.create(
            name="Other", organization=self.organization, created_by=self.user
        )
        type(self.workspace_membership).no_workspace_objects.create(
            user=self.user,
            workspace=other,
            organization_membership=self.membership,
            role="workspace_admin",
            level=8,
        )
        headers = {**self.headers, "HTTP_X_WORKSPACE_ID": str(other.pk)}
        claims = self.claims(self.exchange(headers=headers))
        assert claims["auth_time"] == int(old.timestamp())
        assert _reload(self.token).interactive_auth_at == old

    def test_another_sessions_check_does_not_reach_this_one(self):
        other, _ = _access(self.user, interactive_auth_at=timezone.now())
        assert _reload(self.token).interactive_auth_at is None
        assert "auth_time" not in self.claims(self.exchange())
        assert other.interactive_auth_at is not None

    def test_a_session_extension_never_advances_it(self):
        old = timezone.now() - timedelta(hours=2)
        AuthToken.no_workspace_objects.filter(pk=self.token.pk).update(
            interactive_auth_at=old, last_used_at=timezone.now() - timedelta(hours=1)
        )
        self.exchange()  # authenticating slides last_used_at
        token = _reload(self.token)
        assert token.interactive_auth_at == old


@pytest.mark.django_db
class TestLoginsStamp:
    def test_password_login_sets_it_and_only_on_the_new_access_token(self, user, api_client):
        before = timezone.now()
        response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert response.status_code == 200
        access = AuthToken.no_workspace_objects.get(
            user=user, auth_type=AuthTokenType.ACCESS.value
        )
        assert access.interactive_auth_at is not None and access.interactive_auth_at >= before
        refresh = AuthToken.no_workspace_objects.get(
            user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
        )
        assert refresh.interactive_auth_at is None

    def test_totp_second_factor_login_sets_it(self, user, api_client):
        _, _, secret = create_totp_device(user)
        confirm_totp_device(user, pyotp.TOTP(secret).now())
        challenge = create_challenge(user, ["totp"])
        response = api_client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": str(challenge), "code": pyotp.TOTP(secret).now()},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert AuthToken.no_workspace_objects.get(
            user=user, auth_type=AuthTokenType.ACCESS.value
        ).interactive_auth_at is not None

    def test_passkey_login_sets_it(self, user, api_client):
        cache.set(
            "webauthn_auth_challenge:s1",
            json.dumps({"challenge": "YWJj", "user_id": str(user.pk)}),
        )
        with patch(
            "accounts.views.webauthn_views.verify_authentication",
            return_value=(user, object()),
        ):
            response = api_client.post(
                "/accounts/passkey/authenticate/verify/",
                {"credential": {"id": "x"}, "session_id": "s1"},
                format="json",
            )
        assert response.status_code == 200, response.content
        assert AuthToken.no_workspace_objects.get(
            user=user, auth_type=AuthTokenType.ACCESS.value
        ).interactive_auth_at is not None

    def test_token_refresh_never_sets_it(self, user, api_client):
        with patch("accounts.views.user.verify_recaptcha", return_value=True):
            login = api_client.post(
                "/accounts/token/",
                {"email": user.email, "password": "testpassword123"},
                format="json",
            ).json()
            new = api_client.post(
                "/accounts/token/refresh/", {"refresh": login["refresh"]}, format="json"
            ).json()
        sids = AuthToken.no_workspace_objects.filter(
            user=user, auth_type=AuthTokenType.ACCESS.value
        )
        assert sids.count() == 2
        assert sorted(t.interactive_auth_at is None for t in sids) == [False, True]
        assert "access" in new

    def test_silent_and_support_sessions_never_get_it(self, user):
        issue_tokens(user)  # signup and every non-credential path
        issue_sos_tokens(user)
        assert not AuthToken.no_workspace_objects.filter(
            user=user, interactive_auth_at__isnull=False
        ).exists()


@pytest.mark.django_db
class TestStepUp:
    def _client(self, bearer):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer}")
        return client

    def test_password_step_up_stamps_only_its_own_sid(self, user):
        mine, bearer = _access(user)
        other, _ = _access(user)
        response = self._client(bearer).post(
            "/accounts/step-up/password/", {"password": "testpassword123"}, format="json"
        )
        assert response.status_code == 200, response.content
        assert _reload(mine).interactive_auth_at is not None
        assert response.json()["auth_time"] == int(_reload(mine).interactive_auth_at.timestamp())
        assert _reload(other).interactive_auth_at is None

    def test_a_wrong_password_stamps_nothing_and_locks_out(self, user):
        mine, bearer = _access(user)
        client = self._client(bearer)
        for _ in range(5):
            assert (
                client.post(
                    "/accounts/step-up/password/", {"password": "nope"}, format="json"
                ).status_code
                == 400
            )
        assert _reload(mine).interactive_auth_at is None
        locked = client.post(
            "/accounts/step-up/password/", {"password": "testpassword123"}, format="json"
        )
        assert locked.status_code == 429
        assert _reload(mine).interactive_auth_at is None

    def test_no_client_time_is_accepted(self, user):
        mine, bearer = _access(user)
        response = self._client(bearer).post(
            "/accounts/step-up/password/",
            {"password": "testpassword123", "auth_time": 1},
            format="json",
        )
        assert response.status_code == 400
        assert _reload(mine).interactive_auth_at is None

    def test_a_refresh_token_or_no_session_cannot_step_up(self, user):
        refresh = AuthToken.no_workspace_objects.create(
            user=user, auth_type="refresh", is_active=True, last_used_at=timezone.now()
        )
        bearer = generate_encrypted_message({"id": str(refresh.pk), "user_id": str(user.pk)})
        response = self._client(bearer).post(
            "/accounts/step-up/password/", {"password": "testpassword123"}, format="json"
        )
        assert response.status_code in (401, 403)
        assert _reload(refresh).interactive_auth_at is None
        anonymous = APIClient().post(
            "/accounts/step-up/password/", {"password": "testpassword123"}, format="json"
        )
        assert anonymous.status_code in (401, 403)

    def test_passkey_step_up_stamps_its_own_sid_for_the_requesting_person(self, user):
        mine, bearer = _access(user)
        other, _ = _access(user)
        cache.set(
            "webauthn_auth_challenge:s1",
            json.dumps({"challenge": "YWJj", "user_id": str(user.pk)}),
        )
        with patch(
            "accounts.views.step_up.verify_authentication", return_value=(user, object())
        ):
            response = self._client(bearer).post(
                "/accounts/step-up/passkey/",
                {"credential": {"id": "x"}, "session_id": "s1"},
                format="json",
            )
        assert response.status_code == 200, response.content
        assert _reload(mine).interactive_auth_at is not None
        assert _reload(other).interactive_auth_at is None
        # the challenge is one use
        again = self._client(bearer).post(
            "/accounts/step-up/passkey/",
            {"credential": {"id": "x"}, "session_id": "s1"},
            format="json",
        )
        assert again.status_code == 400

    def test_a_passkey_challenge_issued_to_someone_else_is_refused(self, user):
        mine, bearer = _access(user)
        cache.set(
            "webauthn_auth_challenge:s2",
            json.dumps({"challenge": "YWJj", "user_id": None}),
        )
        with patch(
            "accounts.views.step_up.verify_authentication", return_value=(user, object())
        ) as verify:
            response = self._client(bearer).post(
                "/accounts/step-up/passkey/",
                {"credential": {"id": "x"}, "session_id": "s2"},
                format="json",
            )
        assert response.status_code == 400
        verify.assert_not_called()
        assert _reload(mine).interactive_auth_at is None
