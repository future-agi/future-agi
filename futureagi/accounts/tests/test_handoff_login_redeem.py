"""Sign-in redirects carry a one-time code in the fragment, redeemed once.

``login_handoff_redirect`` sends the browser to the app with
``#handoff=<code>&kind=<sso|saml|aws_marketplace>`` and sets the code's binder
cookie. The redeem endpoint returns the session for that code exactly once, to
the same browser, from one of the app's origins, inside the code's lifetime.
The views are called directly on a per-test LocMem cache; only the AWS
Marketplace launch case uses the database, for a real session to sign in with.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIRequestFactory

from accounts.authentication import decode_token
from accounts.aws_marketplace_utils import _issue_launch_tokens
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.services import handoff_exchange as services
from accounts.services.handoff_exchange import (
    BINDER_COOKIE_HOST_PREFIX,
    BINDER_COOKIE_PREFIX,
    HANDOFF_CODE_TTL_SECONDS,
    KIND_AWS_MARKETPLACE,
    KIND_SAML,
    KIND_SSO,
    binder_cookie_name,
)
from accounts.views import aws_marketplace as aws_views
from accounts.views import handoff_exchange as views

APP_ORIGIN = "https://app.handoff.test"
FRONTEND_ORIGIN = "https://ui.handoff.test"
NEXT_URL = f"{APP_ORIGIN}/dashboard/develop"
ACCESS = "synthetic-handoff-access-marker"
REFRESH = "synthetic-handoff-refresh-marker"
# The one categorical failure body every unusable redeem returns.
FAILED = views.HANDOFF_REFUSED_BODY


@pytest.fixture
def handoff_env(settings: Any) -> Iterator[Any]:
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"handoff-login-{uuid.uuid4()}",
        }
    }
    settings.APP_BASE_URL = APP_ORIGIN
    settings.FRONTEND_URL = ""
    settings.FRONTEND_BASE_URL = ""
    settings.ENV_TYPE = "local"
    cache.clear()
    yield settings
    cache.clear()


def _fragment(response: Any) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(response["Location"]).fragment)


def _issued(response: Any) -> tuple[str, str, str]:
    """The code, its binder cookie's name and the binder a redirect carries."""
    code = dict(_fragment(response))["handoff"]
    name = binder_cookie_name(code)
    return code, name, response.cookies[name].value


def _redeem(
    code: str,
    kind: str,
    *,
    cookie: str | None = None,
    origin: str | None = APP_ORIGIN,
) -> Any:
    """POST the code as the app does, with ``cookie`` as the Cookie header."""
    headers: dict[str, str] = {}
    if origin is not None:
        headers["HTTP_ORIGIN"] = origin
    if cookie is not None:
        headers["HTTP_COOKIE"] = cookie
    request = APIRequestFactory().post(
        reverse("handoff-redeem"),
        {"code": code, "kind": kind},
        format="json",
        **headers,
    )
    return views.HandoffRedeemView.as_view()(request)


def _redirect(kind: str = KIND_SSO, **extra: str | None) -> Any:
    return views.login_handoff_redirect(NEXT_URL, kind, ACCESS, REFRESH, extra=extra)


def _assert_failed(response: Any) -> None:
    assert response.status_code == 400
    assert response.data == FAILED
    assert "access" not in response.data


def test_redirect_carries_only_a_code_in_the_fragment(handoff_env: Any) -> None:
    next_path = "/dashboard/a b?x=1&y=2"
    response = _redirect(is_new_user="true", next=next_path, auth=None)

    assert response.status_code == 302
    location = urlsplit(response["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == NEXT_URL
    assert location.query == ""
    assert ACCESS not in response["Location"]
    assert REFRESH not in response["Location"]
    pairs = _fragment(response)
    # The code and its kind first, then the fields the app reads; None is left
    # out, and every value is URL-encoded.
    assert [key for key, _ in pairs] == ["handoff", "kind", "is_new_user", "next"]
    fields = dict(pairs)
    assert fields["kind"] == KIND_SSO
    assert fields["is_new_user"] == "true"
    assert fields["next"] == next_path
    assert "&y=2" not in location.fragment
    assert len(fields["handoff"]) == 43


def test_redirect_sets_a_short_lived_http_only_binder(handoff_env: Any) -> None:
    response = _redirect()
    code, name, binder = _issued(response)

    assert name == binder_cookie_name(code)
    assert name.startswith(BINDER_COOKIE_PREFIX)
    cookie = response.cookies[name]
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"
    assert cookie["path"] == "/"
    assert cookie["domain"] == ""
    assert int(cookie["max-age"]) == HANDOFF_CODE_TTL_SECONDS
    assert len(binder) == 43
    assert binder != code


def test_https_binder_is_a_host_only_secure_cookie(handoff_env: Any) -> None:
    handoff_env.ENV_TYPE = "production"
    response = _redirect(kind=KIND_SAML, auth="saml")
    code, name, binder = _issued(response)

    assert name.startswith(BINDER_COOKIE_HOST_PREFIX + BINDER_COOKIE_PREFIX)
    assert response.cookies[name]["secure"] is True
    redeemed = _redeem(code, KIND_SAML, cookie=f"{name}={binder}")
    assert redeemed.status_code == 200
    assert redeemed.data == {"access": ACCESS, "refresh": REFRESH}


@pytest.mark.parametrize("kind", [KIND_SSO, KIND_SAML])
def test_each_login_kind_redeems_once_in_its_browser(
    handoff_env: Any, kind: str
) -> None:
    code, name, binder = _issued(_redirect(kind=kind))

    redeemed = _redeem(code, kind, cookie=f"{name}={binder}")

    assert redeemed.status_code == 200
    assert redeemed.data == {"access": ACCESS, "refresh": REFRESH}
    # The binder goes with its code.
    assert redeemed.cookies[name].value == ""
    assert int(redeemed.cookies[name]["max-age"]) == 0
    _assert_failed(_redeem(code, kind, cookie=f"{name}={binder}"))


def test_redeem_responses_are_never_stored_or_sent_as_referrer(
    handoff_env: Any,
) -> None:
    code, name, binder = _issued(_redirect())
    for response in (
        _redeem(code, KIND_SSO, cookie=f"{name}={binder}"),
        _redeem(code, KIND_SSO, cookie=f"{name}={binder}"),
    ):
        assert response["Cache-Control"] == "no-store"
        assert response["Pragma"] == "no-cache"
        assert response["Referrer-Policy"] == "no-referrer"


def test_wrong_kind_spends_the_code(handoff_env: Any) -> None:
    code, name, binder = _issued(_redirect(kind=KIND_SSO))

    _assert_failed(_redeem(code, KIND_SAML, cookie=f"{name}={binder}"))
    _assert_failed(_redeem(code, KIND_SSO, cookie=f"{name}={binder}"))


@pytest.mark.parametrize("presented", ["missing", "other-binder", "other-name"])
def test_code_redeems_only_with_its_own_binder(
    handoff_env: Any, presented: str
) -> None:
    code, name, binder = _issued(_redirect())
    other_code, other_name, other_binder = _issued(_redirect())
    cookie = {
        "missing": None,
        # Another sign-in's binder under this code's cookie name.
        "other-binder": f"{name}={other_binder}",
        # This binder, under another code's cookie name.
        "other-name": f"{other_name}={binder}",
    }[presented]

    _assert_failed(_redeem(code, KIND_SSO, cookie=cookie))
    # The other sign-in is untouched and still redeems in its own browser.
    redeemed = _redeem(other_code, KIND_SSO, cookie=f"{other_name}={other_binder}")
    assert redeemed.status_code == 200


@pytest.mark.parametrize(
    "origin", [None, "null", "https://other.example.test", f"{APP_ORIGIN}.example"]
)
def test_redeem_needs_an_app_origin(handoff_env: Any, origin: str | None) -> None:
    code, name, binder = _issued(_redirect())

    _assert_failed(_redeem(code, KIND_SSO, cookie=f"{name}={binder}", origin=origin))
    # The Origin is checked before the code is looked up, so the code is
    # still good for the app itself.
    redeemed = _redeem(code, KIND_SSO, cookie=f"{name}={binder}")
    assert redeemed.status_code == 200


def test_frontend_url_origin_redeems(handoff_env: Any) -> None:
    handoff_env.FRONTEND_URL = FRONTEND_ORIGIN
    code, name, binder = _issued(_redirect())

    redeemed = _redeem(
        code, KIND_SSO, cookie=f"{name}={binder}", origin=FRONTEND_ORIGIN
    )

    assert redeemed.status_code == 200
    assert redeemed.data["access"] == ACCESS


def test_frontend_base_url_origin_redeems(handoff_env: Any) -> None:
    # FRONTEND_BASE_URL is the setting the FRONTEND_URL variable populates.
    handoff_env.FRONTEND_BASE_URL = FRONTEND_ORIGIN
    code, name, binder = _issued(_redirect())

    redeemed = _redeem(
        code, KIND_SSO, cookie=f"{name}={binder}", origin=FRONTEND_ORIGIN
    )

    assert redeemed.status_code == 200


def test_loopback_twin_origin_redeems(handoff_env: Any) -> None:
    handoff_env.APP_BASE_URL = "http://localhost:3000"
    code, name, binder = _issued(_redirect())

    redeemed = _redeem(
        code, KIND_SSO, cookie=f"{name}={binder}", origin="http://127.0.0.1:3000"
    )

    assert redeemed.status_code == 200


def test_forwarded_host_does_not_add_a_redeem_origin(handoff_env: Any) -> None:
    # A forwarded host listed in ALLOWED_HOSTS may mint socket tickets, but
    # only the configured app origins redeem a sign-in code.
    proxied = "proxy.handoff.test"
    handoff_env.ALLOWED_HOSTS = [proxied]
    code, name, binder = _issued(_redirect())
    request = APIRequestFactory().post(
        reverse("handoff-redeem"),
        {"code": code, "kind": KIND_SSO},
        format="json",
        HTTP_ORIGIN=f"https://{proxied}",
        HTTP_COOKIE=f"{name}={binder}",
        HTTP_X_FORWARDED_HOST=proxied,
        HTTP_X_FORWARDED_PROTO="https",
    )
    assert f"https://{proxied}" in views._allowed_ws_origins(request)

    _assert_failed(views.HandoffRedeemView.as_view()(request))
    # Refused on its Origin before the lookup, so the app can still redeem it.
    assert _redeem(code, KIND_SSO, cookie=f"{name}={binder}").status_code == 200


def test_expired_code_does_not_redeem(handoff_env: Any, monkeypatch: Any) -> None:
    code, name, binder = _issued(_redirect())
    later = time.time() + HANDOFF_CODE_TTL_SECONDS + 1
    monkeypatch.setattr(services, "time", SimpleNamespace(time=lambda: later))

    _assert_failed(_redeem(code, KIND_SSO, cookie=f"{name}={binder}"))


def test_code_that_cannot_be_stored_goes_to_the_error_page(
    handoff_env: Any, monkeypatch: Any
) -> None:
    def unstored(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("Handoff code could not be stored.")

    monkeypatch.setattr(views, "issue", unstored)

    response = _redirect(is_new_user="false")

    assert response.status_code == 302
    assert response["Location"].startswith(views.default_error_next_url)
    assert "handoff=" not in response["Location"]
    assert ACCESS not in response["Location"]
    assert not [name for name in response.cookies if BINDER_COOKIE_PREFIX in name]


@pytest.mark.django_db
def test_aws_marketplace_launch_redirects_with_a_code_its_browser_redeems(
    handoff_env: Any, monkeypatch: Any
) -> None:
    org = Organization.objects.create(name="Synthetic AWS launch")
    user = User.objects.create_user(
        email="aws-launch@example.test",
        name="Synthetic Owner",
        password="synthetic-password",
        organization=org,
    )
    # The session the launch issues for an existing customer; only the
    # Marketplace customer lookup in front of it is replaced.
    tokens = _issue_launch_tokens(user)
    launch = ({**tokens, "new_org": False}, None)
    # The module's https APP_URL differs; the launch lands on APP_BASE_URL.
    monkeypatch.setattr(aws_views, "APP_URL", "https://aws-module.handoff.test")
    monkeypatch.setattr(aws_views, "process_aws_launch_software", lambda _: launch)
    request = APIRequestFactory().post(
        "/accounts/aws-marketplace/launch-software/",
        data="x-amzn-marketplace-token=synthetic-registration-value",
        content_type="application/x-www-form-urlencoded",
    )

    response = aws_views.aws_marketplace_launch_software(request)

    assert response.status_code == 302
    location = urlsplit(response["Location"])
    landing = f"{location.scheme}://{location.netloc}{location.path}"
    assert landing == f"{APP_ORIGIN}/dashboard/develop"
    assert location.query == ""
    assert tokens["access"] not in response["Location"]
    assert tokens["refresh"] not in response["Location"]
    pairs = _fragment(response)
    assert [key for key, _ in pairs] == ["handoff", "kind", "new_org"]
    assert dict(pairs)["kind"] == KIND_AWS_MARKETPLACE
    # str() of the organization's is_new flag.
    assert dict(pairs)["new_org"] == "False"
    code, name, binder = _issued(response)
    assert len(code) == 43

    redeemed = _redeem(code, KIND_AWS_MARKETPLACE, cookie=f"{name}={binder}")

    assert redeemed.status_code == 200
    assert redeemed.data == {"access": tokens["access"], "refresh": tokens["refresh"]}
    signed_in, _, _ = decode_token(redeemed.data["access"], touch=False)
    assert signed_in.pk == user.pk
    _assert_failed(_redeem(code, KIND_AWS_MARKETPLACE, cookie=f"{name}={binder}"))
