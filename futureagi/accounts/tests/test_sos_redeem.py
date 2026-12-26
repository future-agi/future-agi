"""An SOS link is a one-time code that only the operator who issued it can
redeem, once, within a minute, from the app's own origin; redeeming it starts
a support session of one access token, with no refresh token, that ends an
hour after it began.
"""

import hashlib
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from structlog.testing import capture_logs

from accounts.authentication import decode_token, decrypt_message
from accounts.models.auth_token import (
    SOS_ORIGIN,
    SOS_SESSION_LIFETIME_MINUTES,
    AuthToken,
    AuthTokenType,
)
from accounts.models.user import User
from accounts.services.sos_service import (
    SOS_CODE_TTL_SECONDS,
    build_sos_handoff_url,
    claim_sos_link,
    peek_sos_link,
    start_sos_session,
)
from accounts.services.token_service import issue_tokens

pytestmark = pytest.mark.django_db

APP = "https://app.futureagi.com"


@pytest.fixture(autouse=True)
def _app_url(settings):
    settings.APP_URL = "app.futureagi.com"
    settings.APP_BASE_URL = APP
    settings.ADMIN_REQUIRE_2FA = False


def _staff(organization, label):
    return User.objects.create(
        email=f"{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        name=label.title(),
        organization=organization,
        is_active=True,
        is_staff=True,
    )


@pytest.fixture
def operator(organization):
    return _staff(organization, "operator")


@pytest.fixture
def other_operator(organization):
    return _staff(organization, "other-operator")


def _issue(target, operator, source="django_admin_copy_link"):
    url, error = build_sos_handoff_url(str(target.id), source=source, operator=operator)
    assert error is None
    return parse_qs(urlsplit(url).query)["code"][0]


def _signed_in(account, **client_options):
    client = Client(**client_options)
    client.force_login(account)
    return client


def _redeem(client, code, origin=APP, **extra):
    headers = {"HTTP_ORIGIN": origin} if origin is not None else {}
    data = {"code": code} if code is not None else {}
    return client.post(reverse("sos-redeem"), data, **headers, **extra)


def _support_rows(target):
    return AuthToken.objects.filter(user=target)


class TestTheIssuingOperatorRedeems:
    def test_with_their_admin_session(self, operator, user):
        code = _issue(user, operator)

        with capture_logs() as logs:
            response = _redeem(_signed_in(operator), code)

        assert response.status_code == 200, response.content
        access = response.json()["access"]
        assert set(response.json()) == {"access"}
        assert response["Cache-Control"] == "no-store"
        assert response["Access-Control-Allow-Origin"] == APP
        assert response["Access-Control-Allow-Credentials"] == "true"

        # One access row, marked as a support session, and no refresh row.
        rows = list(_support_rows(user).values_list("auth_type", "auth_origin"))
        assert rows == [(AuthTokenType.ACCESS.value, SOS_ORIGIN)]
        assert "refresh_id" not in decrypt_message(access)
        assert decode_token(access)[0] == user

        events = [entry["event"] for entry in logs]
        assert "sos_login_started" in events
        redeemed = next(e for e in logs if e["event"] == "sos_link_redeemed")
        assert redeemed["operator_id"] == str(operator.id)
        assert redeemed["target_user_id"] == str(user.id)
        assert redeemed["proved_by"] == "admin_session"

    @pytest.mark.parametrize("carrier", ["body", "header"])
    def test_with_their_own_app_sign_in(self, operator, user, carrier):
        code = _issue(user, operator)
        own = issue_tokens(operator, accept_invites=False)["access"]
        client = Client()

        if carrier == "body":
            response = client.post(
                reverse("sos-redeem"),
                {"code": code, "operator_token": own},
                HTTP_ORIGIN=APP,
            )
        else:
            response = _redeem(client, code, HTTP_AUTHORIZATION=f"Bearer {own}")

        assert response.status_code == 200, response.content
        assert _support_rows(user).count() == 1

    @pytest.mark.parametrize("proof", ["admin_session", "operator_token"])
    def test_with_the_pages_form_encoded_post(self, operator, user, proof):
        """The /sos page posts URLSearchParams: a form-encoded simple request,
        so the browser sends no preflight. The view reads that body whatever
        the API's default parsers are."""
        code = _issue(user, operator)
        fields = {"code": code}
        if proof == "operator_token":
            client = Client()
            fields["operator_token"] = issue_tokens(operator, accept_invites=False)[
                "access"
            ]
        else:
            client = _signed_in(operator)

        response = client.post(
            reverse("sos-redeem"),
            urlencode(fields),
            content_type="application/x-www-form-urlencoded;charset=UTF-8",
            HTTP_ORIGIN=APP,
        )

        assert response.status_code == 200, response.content
        assert set(response.json()) == {"access"}
        assert _support_rows(user).count() == 1

    def test_a_cross_origin_post_needs_no_csrf_token(self, operator, user):
        """The page posts from the app's origin, which holds no CSRF cookie
        for the API; the origin check and the issuer check guard it."""
        code = _issue(user, operator)

        response = _redeem(_signed_in(operator, enforce_csrf_checks=True), code)

        assert response.status_code == 200, response.content

    def test_origin_with_the_default_port_is_the_same_origin(
        self, operator, user, settings
    ):
        settings.APP_BASE_URL = "https://app.futureagi.com:443"
        code = _issue(user, operator)

        response = _redeem(_signed_in(operator), code, origin=APP)

        assert response.status_code == 200, response.content


class TestAnyoneElseIsRefused:
    def test_another_staff_users_admin_session(self, operator, other_operator, user):
        code = _issue(user, operator)

        with capture_logs() as logs:
            refused = _redeem(_signed_in(other_operator), code)

        assert refused.status_code == 403
        assert refused.content == b""
        assert _support_rows(user).count() == 0
        entry = next(e for e in logs if e["event"] == "sos_redeem_refused")
        assert entry["reason"] == "not_issuer"
        assert entry["caller_id"] == str(other_operator.id)

        # The code is left for the operator who issued it.
        assert _redeem(_signed_in(operator), code).status_code == 200

    def test_a_client_with_no_sign_in(self, operator, user):
        code = _issue(user, operator)

        refused = _redeem(Client(), code)

        assert refused.status_code == 403
        assert refused.content == b""
        assert _support_rows(user).count() == 0
        assert peek_sos_link(code) is not None

    def test_another_users_app_sign_in(self, operator, user):
        code = _issue(user, operator)
        theirs = issue_tokens(user, accept_invites=False)["access"]

        refused = _redeem(Client(), code, HTTP_AUTHORIZATION=f"Bearer {theirs}")

        assert refused.status_code == 403
        assert _support_rows(user).filter(auth_origin=SOS_ORIGIN).count() == 0

    def test_a_non_staff_admin_session(self, operator, user):
        code = _issue(user, operator)

        assert _redeem(_signed_in(user), code).status_code == 403

    def test_an_admin_session_that_has_not_passed_the_second_step(
        self, operator, user, settings
    ):
        from tfc.admin_site import VERIFIED_SESSION_KEY

        settings.ADMIN_REQUIRE_2FA = True
        code = _issue(user, operator)

        assert _redeem(_signed_in(operator), code).status_code == 403
        assert _support_rows(user).count() == 0

        client = _signed_in(operator)
        session = client.session
        session[VERIFIED_SESSION_KEY] = str(operator.pk)
        session.save()
        assert _redeem(client, code).status_code == 200

    @pytest.mark.parametrize(
        "origin",
        [
            None,
            "null",
            "https://evil.example",
            "http://app.futureagi.com",
            APP + ":8443",
        ],
    )
    def test_a_request_not_from_the_apps_origin(self, operator, user, origin):
        code = _issue(user, operator)

        refused = _redeem(_signed_in(operator), code, origin=origin)

        assert refused.status_code == 403
        assert refused.content == b""
        assert "Access-Control-Allow-Origin" not in refused
        assert "Access-Control-Allow-Credentials" not in refused
        assert _support_rows(user).count() == 0
        assert peek_sos_link(code) is not None


class TestACodeWorksOnceWithinAMinute:
    def test_a_second_redeem_is_refused(self, operator, user):
        code = _issue(user, operator)
        client = _signed_in(operator)

        assert _redeem(client, code).status_code == 200
        again = _redeem(client, code)

        assert again.status_code == 410
        assert again.content == b""
        assert _support_rows(user).count() == 1

    def test_only_one_of_two_concurrent_claims_wins(self, operator, user):
        code = _issue(user, operator)

        assert [claim_sos_link(code), claim_sos_link(code)] == [True, False]

    def test_an_expired_code_is_refused(self, operator, user):
        code = _issue(user, operator)
        # What the cache does once SOS_CODE_TTL_SECONDS have passed.
        cache.delete(f"sos_link_code:{hashlib.sha256(code.encode()).hexdigest()}")

        assert _redeem(_signed_in(operator), code).status_code == 410
        assert _support_rows(user).count() == 0

    @pytest.mark.parametrize("code", [None, "", "x" * 43, "short", "x" * 500])
    def test_an_unknown_or_malformed_code_is_refused(self, operator, code):
        assert _redeem(_signed_in(operator), code).status_code == 410

    def test_the_code_lives_for_a_minute(self):
        assert SOS_CODE_TTL_SECONDS == 60

    def test_a_target_deactivated_since_the_link_gets_no_session(self, operator, user):
        code = _issue(user, operator)
        User.objects.filter(pk=user.pk).update(is_active=False)

        assert _redeem(_signed_in(operator), code).status_code == 410
        assert _support_rows(user).count() == 0


class TestTheAnswerIsReadableOnlyByTheApp:
    @pytest.mark.parametrize(
        "cors",
        [
            {"CORS_ALLOW_ALL_ORIGINS": True, "CORS_ALLOW_CREDENTIALS": False},
            {"CORS_ALLOW_ALL_ORIGINS": True, "CORS_ALLOW_CREDENTIALS": True},
            {
                "CORS_ALLOW_ALL_ORIGINS": False,
                "CORS_ALLOWED_ORIGINS": [APP],
                "CORS_ALLOW_CREDENTIALS": True,
            },
            {
                "CORS_ALLOW_ALL_ORIGINS": False,
                "CORS_ALLOWED_ORIGINS": [],
                "CORS_ALLOW_CREDENTIALS": False,
            },
        ],
    )
    def test_whatever_the_cors_settings(self, operator, user, settings, cors):
        for name, value in cors.items():
            setattr(settings, name, value)
        code = _issue(user, operator)

        response = _redeem(_signed_in(operator), code)

        assert response.status_code == 200
        assert response["Access-Control-Allow-Origin"] == APP
        assert response["Access-Control-Allow-Credentials"] == "true"
        assert "Origin" in response["Vary"]


class TestTheSupportSessionEndsAfterAnHour:
    def _row_id(self, access):
        return decrypt_message(access)["id"]

    def test_within_the_hour_it_authenticates(self, user):
        access = start_sos_session(user, source="test")["access"]
        AuthToken.objects.filter(id=self._row_id(access)).update(
            created_at=timezone.now()
            - timedelta(minutes=SOS_SESSION_LIFETIME_MINUTES - 1)
        )

        assert decode_token(access)[0] == user

    @pytest.mark.parametrize("warm_cache", [False, True])
    def test_after_the_hour_it_is_refused_however_recently_used(self, user, warm_cache):
        access = start_sos_session(user, source="test")["access"]
        if warm_cache:
            decode_token(access)
        AuthToken.objects.filter(id=self._row_id(access)).update(
            created_at=timezone.now()
            - timedelta(minutes=SOS_SESSION_LIFETIME_MINUTES + 1),
            last_used_at=timezone.now(),
        )

        with pytest.raises(AuthenticationFailed):
            decode_token(access)
        assert AuthToken.objects.get(id=self._row_id(access)).is_active is False

    def test_after_the_hour_a_no_touch_check_refuses_and_changes_nothing(self, user):
        access = start_sos_session(user, source="test")["access"]
        AuthToken.objects.filter(id=self._row_id(access)).update(
            created_at=timezone.now()
            - timedelta(minutes=SOS_SESSION_LIFETIME_MINUTES + 1),
            last_used_at=timezone.now(),
        )

        with pytest.raises(AuthenticationFailed):
            decode_token(access, touch=False)
        assert AuthToken.objects.get(id=self._row_id(access)).is_active is True

    def test_an_ordinary_session_is_not_capped(self, user):
        access = issue_tokens(user, accept_invites=False)["access"]
        AuthToken.objects.filter(id=self._row_id(access)).update(
            created_at=timezone.now() - timedelta(days=1)
        )

        assert decode_token(access)[0] == user


def test_handoff_exchange_keeps_sos_browser_bound():
    """Defense-in-depth: KIND_SOS stays browser-bound in handoff_exchange."""
    from accounts.services.handoff_exchange import (
        BROWSER_BOUND_KINDS,
        KIND_SOS,
        issue,
    )

    assert KIND_SOS in BROWSER_BOUND_KINDS
    with pytest.raises(ValueError, match="Invalid handoff binder"):
        issue(KIND_SOS, {"access": "tok"}, binder="not-a-valid-binder")
