"""Login and password reset answer the same way whatever the account state.

- Login: a wrong password gets the same response for an active account, a
  deactivated account and an address with no account. Each case hashes the
  password once, and no setting is saved before the password is verified.
- Password reset: an account in an organization that signs in through SSO
  gets the same response as an address with no account, and no email.
"""

from unittest.mock import patch

import pytest
from django.contrib.auth.hashers import check_password as real_check_password
from django.core.cache import cache
from rest_framework import status

from accounts.models import User

PASSWORD = "testpassword123"
WRONG_PASSWORD = "not-the-password-1"


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def deactivated_user(organization, db):
    from tfc.constants.roles import OrganizationRoles

    return User.objects.create_user(
        email="uniform-deactivated@futureagi.com",
        password=PASSWORD,
        name="Deactivated Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )


def _login(api_client, email, password, remember_me=False):
    cache.clear()
    return api_client.post(
        "/accounts/token/",
        {"email": email, "password": password, "remember_me": remember_me},
        format="json",
    )


def _result(response):
    data = response.json()
    return data.get("result", data)


@pytest.mark.integration
@pytest.mark.api
class TestLoginWrongPassword:
    def test_same_response_for_every_account_state(
        self, api_client, user, deactivated_user
    ):
        responses = {
            "active": _login(api_client, user.email, WRONG_PASSWORD),
            "deactivated": _login(api_client, deactivated_user.email, WRONG_PASSWORD),
            "unknown": _login(
                api_client, "uniform-nobody@futureagi.com", WRONG_PASSWORD
            ),
        }

        statuses = {state: r.status_code for state, r in responses.items()}
        assert set(statuses.values()) == {status.HTTP_400_BAD_REQUEST}, statuses
        bodies = {state: _result(r) for state, r in responses.items()}
        assert bodies["deactivated"] == bodies["active"] == bodies["unknown"]
        assert bodies["active"]["error_code"] == "LOGIN_INVALID_CREDENTIALS"

    def test_password_is_hashed_once_in_every_account_state(
        self, api_client, user, deactivated_user
    ):
        for email in (
            user.email,
            deactivated_user.email,
            "uniform-nobody@futureagi.com",
        ):
            with patch(
                "accounts.views.user.check_password", side_effect=real_check_password
            ) as checked:
                _login(api_client, email, WRONG_PASSWORD)
            assert checked.call_count == 1, email
            assert checked.call_args.args[0] == WRONG_PASSWORD

    def test_no_setting_is_saved_before_the_password_is_verified(
        self, api_client, user, deactivated_user
    ):
        for account, password in (
            (user, WRONG_PASSWORD),
            (deactivated_user, WRONG_PASSWORD),
            (deactivated_user, PASSWORD),
        ):
            _login(api_client, account.email, password, remember_me=True)
            account.refresh_from_db()
            assert not (account.config or {}).get("remember_me"), account.email

    def test_settings_are_saved_after_a_verified_password(self, api_client, user):
        _login(api_client, user.email, PASSWORD, remember_me=True)

        user.refresh_from_db()
        assert user.config["remember_me"] is True


@pytest.mark.integration
@pytest.mark.api
class TestLoginDeactivatedAccount:
    def test_reported_only_after_the_correct_password(
        self, api_client, deactivated_user
    ):
        response = _login(api_client, deactivated_user.email, PASSWORD)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _result(response)["error_code"] == "LOGIN_ACCOUNT_DEACTIVATED"

    def test_wrong_password_counts_as_a_failed_attempt(
        self, api_client, deactivated_user
    ):
        cache.clear()
        first = api_client.post(
            "/accounts/token/",
            {"email": deactivated_user.email, "password": WRONG_PASSWORD},
            format="json",
        )
        second = api_client.post(
            "/accounts/token/",
            {"email": deactivated_user.email, "password": WRONG_PASSWORD},
            format="json",
        )

        assert (
            _result(second)["remaining_attempts"]
            == _result(first)["remaining_attempts"] - 1
        )


@pytest.fixture
def no_outbound_email():
    with (
        patch("accounts.views.signup.email_helper") as mail,
        patch("accounts.views.signup.track_mixpanel_event"),
    ):
        yield mail


def _reset(api_client, email):
    return api_client.post(
        "/accounts/password-reset-initiate/",
        {"email": email},
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("oss", [False, True])
class TestPasswordResetForSsoAccount:
    def test_same_response_as_an_address_with_no_account(
        self, api_client, user, db, no_outbound_email, oss
    ):
        from accounts.models.auth_token import AuthToken
        from saml2_auth.models import SAMLMetadataModel

        SAMLMetadataModel.objects.create(
            organization=user.organization,
            identity_type=SAMLMetadataModel.IDENTITY_OKTA,
            relay_state="uniform-relay",
        )
        unknown = "uniform-nobody@futureagi.com"
        tokens_before = AuthToken.objects.filter(user=user).count()

        with patch("accounts.views.signup.is_oss", return_value=oss):
            sso = _reset(api_client, user.email)
            nobody = _reset(api_client, unknown)

        assert sso.status_code == nobody.status_code
        # The message names the address that was entered; otherwise the two
        # responses are identical.
        assert str(sso.json()).replace(user.email, "<address>") == str(
            nobody.json()
        ).replace(unknown, "<address>")
        no_outbound_email.assert_not_called()
        assert AuthToken.objects.filter(user=user).count() == tokens_before

    def test_account_without_sso_still_gets_a_reset_email(
        self, api_client, user, db, no_outbound_email, oss
    ):
        with (
            patch("accounts.views.signup.is_oss", return_value=oss),
            patch("accounts.views.signup.email_delivery_configured", return_value=True),
            patch(
                "accounts.views.signup.oss_reset_link_in_response", return_value=False
            ),
        ):
            response = _reset(api_client, user.email)

        assert response.status_code == status.HTTP_200_OK
        no_outbound_email.assert_called_once()
