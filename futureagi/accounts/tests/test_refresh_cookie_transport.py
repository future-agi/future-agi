"""The web app's refresh token travels in the HttpOnly fi_refresh cookie.

accounts/middleware/refresh_cookie.py, wired in by tfc/settings/refresh_cookie.py.
The sign-in, refresh and logout tests run the real views through the
middleware stack, wired into the test settings as the deployed settings wire
it; the others call the middleware with stub views.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.http import JsonResponse
from django.test import RequestFactory
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import decrypt_message
from accounts.middleware.refresh_cookie import (
    REFRESH_COOKIE_MAX_AGE_SECONDS,
    REFRESH_COOKIE_NAME,
    TOKEN_TRANSPORT_HEADER,
    RefreshTokenCookieMiddleware,
    cookie_refresh_token,
    is_trusted_origin,
)
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.services.token_service import issue_tokens
from accounts.throttles import refresh_token_claims
from tfc.settings.refresh_cookie import (
    CORS_MIDDLEWARE,
    REFRESH_COOKIE_MIDDLEWARE,
    refresh_cookie_options,
    with_refresh_cookie_middleware,
    with_token_transport_header,
)
from tfc.settings.refresh_cookie import (
    TOKEN_TRANSPORT_HEADER as CORS_TRANSPORT_HEADER,
)
from tfc.settings.settings import CORS_ALLOW_HEADERS as DEPLOYED_CORS_ALLOW_HEADERS
from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE

PASSWORD = "testpassword123"
APP_ORIGIN = "http://localhost:3000"  # in the default CSRF_TRUSTED_ORIGINS
FOREIGN_ORIGIN = "https://attacker.example"
COOKIE_HEADERS = {
    "HTTP_X_FI_TOKEN_TRANSPORT": "cookie",
    "HTTP_ORIGIN": APP_ORIGIN,
}


def _sign_in(client, user, *, remember_me=False, **headers):
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        return client.post(
            "/accounts/token/",
            {"email": user.email, "password": PASSWORD, "remember_me": remember_me},
            format="json",
            **headers,
        )


def _refresh(client, body=None, **headers):
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        return client.post(
            "/accounts/token/refresh/", body or {}, format="json", **headers
        )


def _refresh_row(user):
    return AuthToken.objects.get(
        user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
    )


@pytest.fixture
def refresh_cookie_wired(settings):
    """The test settings' own middleware list, wired as tfc/settings/settings.py
    wires the deployed one: the refresh-cookie middleware just outside CORS."""
    settings.MIDDLEWARE = with_refresh_cookie_middleware(settings.MIDDLEWARE)


# --- the real views ---------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.usefixtures("refresh_cookie_wired")
class TestSignInRefreshLogout:
    def test_sign_in_puts_the_refresh_token_in_an_http_only_cookie(self, user):
        client = APIClient()
        response = _sign_in(client, user, **COOKIE_HEADERS)

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["access"]
        assert "refresh" not in body
        cookie = response.cookies[REFRESH_COOKIE_NAME]
        assert cookie["httponly"]
        assert cookie["path"] == "/accounts/"
        assert cookie["samesite"] == "Lax"
        # Plain-http local dev: a Secure cookie would never be stored.
        assert not cookie["secure"]
        # No "remember me": a session cookie.
        assert cookie["max-age"] == ""
        claims = decrypt_message(cookie.value)
        assert claims["id"] == str(_refresh_row(user).id)

    def test_remember_me_keeps_the_cookie_for_the_refresh_lifetime(self, user):
        response = _sign_in(APIClient(), user, remember_me=True, **COOKIE_HEADERS)

        assert response.status_code == status.HTTP_200_OK, response.content
        cookie = response.cookies[REFRESH_COOKIE_NAME]
        assert cookie["max-age"] == REFRESH_COOKIE_MAX_AGE_SECONDS

    def test_clients_without_the_header_keep_the_refresh_token_in_the_body(self, user):
        response = _sign_in(APIClient(), user)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["refresh"]
        assert REFRESH_COOKIE_NAME not in response.cookies

    def test_a_foreign_origin_is_refused_before_the_view_runs(self, user):
        response = _sign_in(
            APIClient(),
            user,
            HTTP_X_FI_TOKEN_TRANSPORT="cookie",
            HTTP_ORIGIN=FOREIGN_ORIGIN,
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert REFRESH_COOKIE_NAME not in response.cookies
        assert not AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.REFRESH.value
        ).exists()

    def test_a_missing_origin_is_refused(self, user):
        response = _sign_in(APIClient(), user, HTTP_X_FI_TOKEN_TRANSPORT="cookie")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_refresh_reads_the_cookie(self, user):
        client = APIClient()
        assert _sign_in(client, user, **COOKIE_HEADERS).status_code == 200

        response = _refresh(client, **COOKIE_HEADERS)

        assert response.status_code == status.HTTP_200_OK, response.content
        access = decrypt_message(response.json()["access"])
        assert access["refresh_id"] == str(_refresh_row(user).id)

    def test_the_cookie_is_not_used_without_the_header(self, user):
        client = APIClient()
        assert _sign_in(client, user, **COOKIE_HEADERS).status_code == 200

        response = _refresh(client, HTTP_ORIGIN=APP_ORIGIN)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "access" not in response.json()

    def test_the_cookie_is_not_used_from_a_foreign_origin(self, user):
        client = APIClient()
        assert _sign_in(client, user, **COOKIE_HEADERS).status_code == 200

        response = _refresh(
            client, HTTP_X_FI_TOKEN_TRANSPORT="cookie", HTTP_ORIGIN=FOREIGN_ORIGIN
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_a_refresh_token_from_the_body_moves_into_the_cookie(self, user):
        tokens = issue_tokens(user, accept_invites=False)

        response = _refresh(
            APIClient(), {"refresh": tokens["refresh"]}, **COOKIE_HEADERS
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.cookies[REFRESH_COOKIE_NAME].value == tokens["refresh"]
        assert response.cookies[REFRESH_COOKIE_NAME]["httponly"]

    def test_api_clients_refresh_with_the_body_as_before(self, user):
        tokens = issue_tokens(user, accept_invites=False)

        response = _refresh(APIClient(), {"refresh": tokens["refresh"]})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert REFRESH_COOKIE_NAME not in response.cookies

    def test_logout_clears_the_cookie(self, user):
        client = APIClient()
        signed_in = _sign_in(client, user, **COOKIE_HEADERS)
        access = signed_in.json()["access"]

        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        with patch("sockets.membership.revalidate_user_sockets"):
            response = client.post(
                "/accounts/logout/", {}, format="json", **COOKIE_HEADERS
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        cleared = response.cookies[REFRESH_COOKIE_NAME]
        assert cleared.value == ""
        assert cleared["max-age"] == 0
        assert cleared["path"] == "/accounts/"
        # The session's refresh token is retired too.
        assert not AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
        ).exists()
        client.credentials()
        assert _refresh(client, **COOKIE_HEADERS).status_code == 400

    def test_logout_clears_the_cookie_when_the_logout_fails(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
        response = client.post("/accounts/logout/", {}, format="json", **COOKIE_HEADERS)

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.cookies[REFRESH_COOKIE_NAME]["max-age"] == 0


@pytest.mark.django_db
@pytest.mark.usefixtures("refresh_cookie_wired")
class TestPreflight:
    def _preflight(self, origin):
        return APIClient().options(
            "/accounts/token/refresh/",
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type,x-fi-token-transport",
        )

    def test_the_app_may_send_the_header_with_credentials(self):
        response = self._preflight(APP_ORIGIN)

        allowed = response["Access-Control-Allow-Headers"].lower()
        assert "x-fi-token-transport" in allowed
        assert response["Access-Control-Allow-Credentials"] == "true"

    def test_a_foreign_origin_gets_no_credentials(self):
        response = self._preflight(FOREIGN_ORIGIN)

        assert not response.has_header("Access-Control-Allow-Credentials")


# --- the middleware with stub views -------------------------------------------


def _middleware(payload, status_code=200):
    def view(request):
        response = JsonResponse(payload, status=status_code)
        # As CommonMiddleware, inside this one, sets it.
        response["Content-Length"] = str(len(response.content))
        return response

    return RefreshTokenCookieMiddleware(view)


def _post(path, origin=APP_ORIGIN, body=None, **extra):
    headers = {"HTTP_X_FI_TOKEN_TRANSPORT": "cookie", **extra}
    if origin:
        headers["HTTP_ORIGIN"] = origin
    return RequestFactory().post(
        path, data=json.dumps(body or {}), content_type="application/json", **headers
    )


def test_a_refresh_token_under_result_moves_into_the_cookie():
    """OSS sign-up answers with its tokens under ``result``."""
    middleware = _middleware(
        {"status": True, "result": {"access": "a", "refresh": "r"}}
    )

    response = middleware(_post("/accounts/signup/"))

    assert json.loads(response.content) == {"status": True, "result": {"access": "a"}}
    assert response.cookies[REFRESH_COOKIE_NAME].value == "r"
    assert response["Content-Length"] == str(len(response.content))


def test_change_password_moves_result_refresh_into_the_cookie():
    middleware = _middleware(
        {
            "status": True,
            "result": {
                "message": "Password changed successfully.",
                "access": "a",
                "refresh": "r",
            },
        }
    )

    response = middleware(_post("/accounts/change-password/"))

    assert json.loads(response.content) == {
        "status": True,
        "result": {"message": "Password changed successfully.", "access": "a"},
    }
    assert response.cookies[REFRESH_COOKIE_NAME].value == "r"
    assert response.cookies[REFRESH_COOKIE_NAME]["httponly"] is True
    assert response["Content-Length"] == str(len(response.content))


def test_an_error_response_sets_no_cookie():
    middleware = _middleware({"refresh": "r"}, status_code=400)

    response = middleware(_post("/accounts/token/"))

    assert REFRESH_COOKIE_NAME not in response.cookies
    assert json.loads(response.content) == {"refresh": "r"}


def test_an_https_app_gets_a_secure_cookie(settings):
    settings.APP_BASE_URL = "https://app.example.com"
    middleware = _middleware({"access": "a", "refresh": "r"})

    response = middleware(_post("/accounts/token/", origin="https://app.example.com"))

    assert response.cookies[REFRESH_COOKIE_NAME]["secure"]


def test_samesite_none_is_always_secure(settings):
    settings.FI_REFRESH_COOKIE_SAMESITE = "None"
    settings.FI_REFRESH_COOKIE_DOMAIN = ".example.com"
    middleware = _middleware({"access": "a", "refresh": "r"})

    response = middleware(_post("/accounts/token/"))

    cookie = response.cookies[REFRESH_COOKIE_NAME]
    assert cookie["samesite"] == "None"
    assert cookie["secure"]
    assert cookie["domain"] == ".example.com"


def test_the_cookie_path_follows_an_api_prefix():
    middleware = _middleware({"access": "a", "refresh": "r"})

    response = middleware(_post("/api/accounts/token/"))

    assert response.cookies[REFRESH_COOKIE_NAME]["path"] == "/api/accounts/"


def test_a_cookie_refresh_hands_the_cookie_to_the_view_and_throttle():
    seen = {}

    def view(request):
        seen["token"] = cookie_refresh_token(request)
        return JsonResponse({"access": "a"})

    request = _post("/accounts/token/refresh/")
    request.COOKIES[REFRESH_COOKIE_NAME] = "from-cookie"
    response = RefreshTokenCookieMiddleware(view)(request)

    assert seen["token"] == "from-cookie"
    # The cookie is not set again.
    assert REFRESH_COOKIE_NAME not in response.cookies


def test_a_body_refresh_is_preferred_over_the_cookie():
    seen = {}

    def view(request):
        seen["token"] = cookie_refresh_token(request)
        return JsonResponse({"access": "a"})

    request = _post("/accounts/token/refresh/", body={"refresh": "from-body"})
    request.COOKIES[REFRESH_COOKIE_NAME] = "from-cookie"
    response = RefreshTokenCookieMiddleware(view)(request)

    assert seen["token"] == ""
    assert response.cookies[REFRESH_COOKIE_NAME].value == "from-body"


def test_the_refresh_throttle_counts_a_cookie_refresh():
    class _Request:
        data: dict = {}
        fi_cookie_refresh_token = "encrypted"

    with patch(
        "accounts.throttles.decrypt_message", return_value={"id": "t", "user_id": "u"}
    ) as decrypt:
        assert refresh_token_claims(_Request()) == {"id": "t", "user_id": "u"}
    decrypt.assert_called_once_with("encrypted")


def test_requests_outside_accounts_are_untouched():
    middleware = _middleware({"refresh": "r"})

    response = middleware(_post("/model-hub/anything/", origin=FOREIGN_ORIGIN))

    assert response.status_code == 200
    assert json.loads(response.content) == {"refresh": "r"}


# --- trusted origins ------------------------------------------------------------


def _request(host="api.example.com"):
    return RequestFactory().post("/accounts/token/", HTTP_HOST=host)


@pytest.mark.parametrize(
    "origin",
    [
        "http://api.example.com:3000",  # the UI on another port of the API host
        "http://localhost:3000",  # CSRF_TRUSTED_ORIGINS
        "https://app.example.com",  # CORS_ALLOWED_ORIGINS
        "https://tenant.wild.example",  # CSRF_TRUSTED_ORIGINS wildcard
        "https://preview-12.example.dev",  # CORS_ALLOWED_ORIGIN_REGEXES
        "https://console.example.org",  # APP_BASE_URL
    ],
)
def test_trusted_origins(settings, origin):
    settings.ALLOWED_HOSTS = ["*"]
    settings.CORS_ALLOWED_ORIGINS = ["https://app.example.com"]
    settings.CSRF_TRUSTED_ORIGINS = ["http://localhost:3000", "https://*.wild.example"]
    settings.CORS_ALLOWED_ORIGIN_REGEXES = [r"^https://preview-\d+\.example\.dev$"]
    settings.APP_BASE_URL = "https://console.example.org/some/path"

    assert is_trusted_origin(_request(), origin)


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "null",
        "https://attacker.example",
        "https://app.example.com.attacker.example",
        "http://app.example.com",  # wrong scheme
        "https://app.example.com/path",
        "javascript:alert(1)",
    ],
)
def test_untrusted_origins(settings, origin):
    settings.ALLOWED_HOSTS = ["*"]
    settings.CORS_ALLOW_ALL_ORIGINS = True  # never taken as trust
    settings.CORS_ALLOWED_ORIGINS = ["https://app.example.com"]
    settings.CSRF_TRUSTED_ORIGINS = []
    settings.CORS_ALLOWED_ORIGIN_REGEXES = []
    settings.APP_BASE_URL = ""

    assert not is_trusted_origin(_request(), origin)


# --- settings wiring ------------------------------------------------------------


def test_the_middleware_sits_just_outside_cors():
    middleware = ["security", "whitenoise", CORS_MIDDLEWARE, "common"]

    wired = with_refresh_cookie_middleware(middleware)

    assert wired == [
        "security",
        "whitenoise",
        REFRESH_COOKIE_MIDDLEWARE,
        CORS_MIDDLEWARE,
        "common",
    ]
    assert with_refresh_cookie_middleware(wired) == wired


def test_the_header_is_allowed_once():
    headers = with_token_transport_header(("accept", "authorization"))

    assert headers == ("accept", "authorization", CORS_TRANSPORT_HEADER)
    assert with_token_transport_header(headers) == headers


def test_the_deployed_settings_carry_the_wiring():
    assert CORS_TRANSPORT_HEADER in DEPLOYED_CORS_ALLOW_HEADERS
    # The test settings take the deployed CORS headers as they are.
    assert CORS_TRANSPORT_HEADER in django_settings.CORS_ALLOW_HEADERS
    assert CORS_TRANSPORT_HEADER == TOKEN_TRANSPORT_HEADER.lower()
    middleware = list(DEPLOYED_MIDDLEWARE)
    assert middleware.count(REFRESH_COOKIE_MIDDLEWARE) == 1
    assert middleware.index(REFRESH_COOKIE_MIDDLEWARE) + 1 == middleware.index(
        CORS_MIDDLEWARE
    )


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, ("Lax", None, None)),
        (
            {
                "FI_REFRESH_COOKIE_SAMESITE": "none",
                "FI_REFRESH_COOKIE_DOMAIN": ".example.com",
                "FI_REFRESH_COOKIE_PATH": "api/accounts",
            },
            ("None", ".example.com", "/api/accounts/"),
        ),
        ({"FI_REFRESH_COOKIE_SAMESITE": "sideways"}, ("Lax", None, None)),
    ],
)
def test_cookie_options_from_the_environment(environ, expected):
    assert tuple(refresh_cookie_options(environ)) == expected
