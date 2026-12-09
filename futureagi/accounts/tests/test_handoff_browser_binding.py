"""A sign-in code redeems only in the browser it was issued to.

This holds for the OAuth callbacks (Google, GitHub, Microsoft; ``kind=sso``),
the SAML completion and the AWS Marketplace launch. The issuing response sets a
short-lived HttpOnly binder cookie. The code redeems once, and only alongside
that cookie; any other redeem gets the categorical refusal and leaves the
caller's own session alone.

Over HTTPS the binder is named __Host-fai_handoff_b_<label> (Secure, Path=/, no
Domain), so a sibling subdomain cannot plant one; local http development keeps
the plain name, since browsers drop a __Host- cookie that is not Secure. The
redeem endpoint matches that name exactly, so a cookie under the plain name, or
one whose name only becomes the binder's once Unicode whitespace is stripped,
is not a binder over HTTPS.

Cookie names are found by prefix on the issuing response, so at the parent
commit these tests fail on their assertions, not on an import.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.services.handoff_exchange import issue, new_binder
from accounts.tests.test_handoff_exchange_cr07_r1 import (
    SYNTHETIC_ACCESS,
    SYNTHETIC_REFRESH,
    SYNTHETIC_SAML_SESSION,
    SYNTHETIC_SESSION,
    _saml_completion,
    _sso_callback,
)
from accounts.views.handoff_exchange import set_binder_cookie

APP_HOST = "app.binding.test"
APP_ORIGIN = f"https://{APP_HOST}"
BINDER_PREFIX = "fai_handoff_b_"
HOST_PREFIX = "__Host-"
BINDER_PREFIXES = (BINDER_PREFIX, f"{HOST_PREFIX}{BINDER_PREFIX}")
# synthetic test value; binder-shaped but never issued
SYNTHETIC_FOREIGN_BINDER = "FAKE-foreign-binder-not-a-credential-000000"
# synthetic test value
SYNTHETIC_SIGNED_IN_BEARER = "FAKE-signed-in-bearer-not-a-credential"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def isolated_handoff_cache(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"handoff-binding-{uuid.uuid4()}",
        }
    }
    settings.APP_URL = APP_HOST
    settings.APP_BASE_URL = APP_ORIGIN
    settings.SAML_LOGIN_ENABLED = True
    cache.clear()
    yield
    cache.clear()


def _saml_issue():
    with _saml_completion("/dashboard/runs") as (response, _issued, _failure):
        return response


def _marketplace_issue():
    from accounts.views import aws_marketplace as views

    with patch.object(
        views,
        "process_aws_launch_software",
        return_value=(
            {
                "access": SYNTHETIC_ACCESS,
                "refresh": SYNTHETIC_REFRESH,
                "new_org": False,
            },
            None,
        ),
    ):
        return views.aws_marketplace_launch_software(
            RequestFactory().post(
                "/accounts/aws-marketplace/launch-software/",
                "x-amzn-marketplace-token=FAKE-registration",
                content_type="application/x-www-form-urlencoded",
            )
        )


def _oauth_issue(provider):
    def issue_with():
        response, _auth_token_model, _account = _sso_callback(provider)
        return response

    return issue_with


OAUTH_SESSION = {"access": SYNTHETIC_SESSION, "refresh": None}

# issuer -> (kind of the code it issues, how it issues one, the session behind it)
ISSUERS = {
    "saml": (
        "saml",
        _saml_issue,
        {"access": SYNTHETIC_SAML_SESSION, "refresh": None},
    ),
    "aws_marketplace": (
        "aws_marketplace",
        _marketplace_issue,
        {"access": SYNTHETIC_ACCESS, "refresh": SYNTHETIC_REFRESH},
    ),
    "google": ("sso", _oauth_issue("google"), OAUTH_SESSION),
    "github": ("sso", _oauth_issue("github"), OAUTH_SESSION),
    "microsoft": ("sso", _oauth_issue("microsoft"), OAUTH_SESSION),
}


class Issued:
    """What the issuing browser holds after the redirect."""

    def __init__(self, issuer):
        self.kind, issue_with, self.session = ISSUERS[issuer]
        self.response = issue_with()
        assert self.response.status_code == 302, self.response
        query = parse_qs(urlsplit(self.response["Location"]).query)
        assert query["kind"] == [self.kind]
        self.code = query["code"][0]
        names = [
            name for name in self.response.cookies if name.startswith(BINDER_PREFIXES)
        ]
        assert len(names) == 1, "the issuing response set no browser binder cookie"
        self.cookie_name = names[0]
        self.morsel = self.response.cookies[self.cookie_name]
        self.binder = self.morsel.value


def _post_redeem(code, kind, *, cookies=None, **headers):
    client = APIClient()
    for name, value in (cookies or {}).items():
        client.cookies[name] = value
    return client.post(
        reverse("handoff-redeem"),
        data=json.dumps({"code": code, "kind": kind}),
        content_type="application/json",
        HTTP_ORIGIN=APP_ORIGIN,
        **headers,
    )


def _refusal(response):
    return response.status_code, response.json()


def _reference_refusal():
    return _refusal(_post_redeem("FAKE-never-issued", "sso"))


BOUND_ISSUERS = pytest.mark.parametrize(
    "issuer", ["saml", "aws_marketplace", "google", "github", "microsoft"]
)


@BOUND_ISSUERS
def test_issuing_response_sets_a_short_lived_httponly_host_only_binder(issuer):
    issued = Issued(issuer)
    morsel = issued.morsel
    assert morsel["httponly"] is True
    assert morsel["samesite"] == "Lax"
    assert morsel["path"] == "/"
    assert morsel["domain"] == ""
    assert 0 < int(morsel["max-age"]) <= 60
    # The binder is not the code and does not travel in the URL.
    assert issued.binder and issued.binder != issued.code
    assert issued.binder not in issued.response["Location"]


@BOUND_ISSUERS
def test_redeem_without_the_binder_cookie_is_refused(issuer):
    issued = Issued(issuer)
    refused = _post_redeem(issued.code, issued.kind)
    assert _refusal(refused) == _reference_refusal()
    assert "access" not in refused.json()


@BOUND_ISSUERS
def test_redeem_with_a_wrong_binder_is_refused(issuer):
    issued = Issued(issuer)
    other = Issued(issuer)
    kind = issued.kind
    for wrong in (SYNTHETIC_FOREIGN_BINDER, other.binder):
        fresh = Issued(issuer)
        refused = _post_redeem(fresh.code, kind, cookies={fresh.cookie_name: wrong})
        assert _refusal(refused) == _reference_refusal()
    # Another sign-in's own cookie does not unlock this code either.
    refused = _post_redeem(issued.code, kind, cookies={other.cookie_name: other.binder})
    assert _refusal(refused) == _reference_refusal()


@BOUND_ISSUERS
def test_issuing_browser_redeems_once_and_its_binder_is_cleared(issuer):
    issued = Issued(issuer)
    cookies = {issued.cookie_name: issued.binder}

    first = _post_redeem(issued.code, issued.kind, cookies=cookies)
    assert first.status_code == 200, first.content
    assert first.json() == issued.session
    assert "no-store" in first["Cache-Control"]
    cleared = first.cookies[issued.cookie_name]
    assert cleared.value == ""
    assert cleared["path"] == "/"
    assert cleared["secure"] == issued.morsel["secure"]

    second = _post_redeem(issued.code, issued.kind, cookies=cookies)
    assert _refusal(second) == _reference_refusal()


@BOUND_ISSUERS
def test_a_refused_binder_attempt_spends_the_code(issuer):
    issued = Issued(issuer)
    refused = _post_redeem(
        issued.code,
        issued.kind,
        cookies={issued.cookie_name: SYNTHETIC_FOREIGN_BINDER},
    )
    assert _refusal(refused) == _reference_refusal()
    late = _post_redeem(
        issued.code, issued.kind, cookies={issued.cookie_name: issued.binder}
    )
    assert _refusal(late) == _reference_refusal()


@BOUND_ISSUERS
def test_signed_in_browser_keeps_its_session_on_a_foreign_code(issuer):
    issued = Issued(issuer)
    # Another browser, signed in to its own account, opens the copied link.
    refused = _post_redeem(
        issued.code,
        issued.kind,
        HTTP_AUTHORIZATION=f"Bearer {SYNTHETIC_SIGNED_IN_BEARER}",
    )
    assert _refusal(refused) == _reference_refusal()
    body = refused.json()
    assert "access" not in body and "refresh" not in body
    # The reply carries no binder for that browser to keep or clear.
    assert not any(BINDER_PREFIX in name for name in refused.cookies)


@pytest.mark.parametrize("kind", ["sso", "saml", "aws_marketplace"])
def test_bound_kind_without_a_binding_fails_closed(kind):
    session = {"access": SYNTHETIC_ACCESS, "refresh": None}
    code = issue(kind, session)
    assert _refusal(_post_redeem(code, kind)) == _reference_refusal()


def test_admin_sign_in_code_redeems_without_a_binder():
    code = issue("sos", {"access": SYNTHETIC_ACCESS, "refresh": SYNTHETIC_REFRESH})
    response = _post_redeem(code, "sos")
    assert response.status_code == 200, response.content
    assert response.json() == {"access": SYNTHETIC_ACCESS, "refresh": SYNTHETIC_REFRESH}
    assert not any(BINDER_PREFIX in name for name in response.cookies)


# --- the __Host- prefix -------------------------------------------------------

BOUND_KINDS = pytest.mark.parametrize("kind", ["sso", "saml", "aws_marketplace"])
BOUND_SESSION = {"access": SYNTHETIC_ACCESS, "refresh": None}


class BoundCode:
    """A browser-bound code and the binder cookie its issuing response set."""

    def __init__(self, kind):
        self.kind = kind
        self.binder = new_binder()
        self.code = issue(kind, dict(BOUND_SESSION), binder=self.binder)
        self.response = set_binder_cookie(HttpResponse(), self.code, self.binder)
        names = [name for name in self.response.cookies if BINDER_PREFIX in name]
        assert len(names) == 1, list(self.response.cookies)
        self.cookie_name = names[0]
        self.morsel = self.response.cookies[self.cookie_name]
        self.plain_name = f"{BINDER_PREFIX}{self.cookie_name.split(BINDER_PREFIX)[1]}"
        self.host_name = f"{HOST_PREFIX}{self.plain_name}"


def _on_the_wire(name):
    """A cookie name as a WSGI server hands it over: UTF-8 bytes read as latin-1."""
    return name.encode().decode("latin-1")


def _post_redeem_with_header(code, kind, cookie_header):
    return APIClient().post(
        reverse("handoff-redeem"),
        data=json.dumps({"code": code, "kind": kind}),
        content_type="application/json",
        HTTP_ORIGIN=APP_ORIGIN,
        HTTP_COOKIE=cookie_header,
    )


@BOUND_KINDS
def test_over_https_the_binder_cookie_is_host_prefixed_secure_and_host_only(kind):
    with override_settings(ENV_TYPE="production"):
        bound = BoundCode(kind)

    assert bound.cookie_name == bound.host_name
    assert bound.cookie_name.startswith(f"{HOST_PREFIX}{BINDER_PREFIX}")
    assert bound.plain_name not in bound.response.cookies
    morsel = bound.morsel
    assert morsel.value == bound.binder
    assert morsel["secure"] is True
    assert morsel["path"] == "/"
    assert morsel["domain"] == ""
    assert morsel["httponly"] is True
    assert morsel["samesite"] == "Lax"
    assert 0 < int(morsel["max-age"]) <= 60
    header = morsel.OutputString()
    assert header.startswith(f"{bound.host_name}=")
    assert "Secure" in header
    assert "Path=/;" in f"{header};"
    assert "Domain" not in header


@BOUND_KINDS
def test_over_https_the_host_prefixed_binder_redeems_once_and_is_cleared(kind):
    with override_settings(ENV_TYPE="production"):
        bound = BoundCode(kind)
        cookies = {bound.host_name: bound.binder}
        first = _post_redeem(bound.code, kind, cookies=cookies)
        second = _post_redeem(bound.code, kind, cookies=cookies)

    assert first.status_code == 200, first.content
    assert first.json() == BOUND_SESSION
    cleared = first.cookies[bound.host_name]
    assert cleared.value == ""
    assert cleared["path"] == "/"
    assert cleared["domain"] == ""
    # A browser ignores a __Host- cookie (even a deletion) that is not Secure.
    assert cleared["secure"] is True
    assert str(cleared["max-age"]) == "0"
    assert bound.plain_name not in first.cookies
    assert _refusal(second) == _reference_refusal()


@BOUND_KINDS
def test_over_https_an_unprefixed_binder_cookie_is_refused(kind):
    with override_settings(ENV_TYPE="production"):
        bound = BoundCode(kind)
        # A sibling subdomain can set the plain name for the parent domain; the
        # redeem must not take it as this browser's binder.
        refused = _post_redeem(
            bound.code, kind, cookies={bound.plain_name: bound.binder}
        )
        late = _post_redeem(bound.code, kind, cookies={bound.host_name: bound.binder})
        reference = _reference_refusal()

    assert _refusal(refused) == reference
    assert "access" not in refused.json()
    # The refused attempt spent the code.
    assert _refusal(late) == reference


@BOUND_KINDS
def test_over_https_an_unprefixed_cookie_does_not_lock_out_the_real_binder(kind):
    with override_settings(ENV_TYPE="production"):
        bound = BoundCode(kind)
        redeemed = _post_redeem(
            bound.code,
            kind,
            cookies={
                bound.plain_name: SYNTHETIC_FOREIGN_BINDER,
                bound.host_name: bound.binder,
            },
        )

    assert redeemed.status_code == 200, redeemed.content
    assert redeemed.json() == BOUND_SESSION


# Unicode whitespace a browser keeps in a cookie name but str.strip() removes.
@pytest.mark.parametrize("disguise", ("\u2000", "\u00a0", "\u3000", "\u0085"))
@BOUND_KINDS
def test_over_https_a_whitespace_disguised_binder_is_refused(kind, disguise):
    with override_settings(ENV_TYPE="production"):
        bound = BoundCode(kind)
        refused = _post_redeem_with_header(
            bound.code,
            kind,
            f"{_on_the_wire(disguise + bound.host_name)}={bound.binder}",
        )
        reference = _reference_refusal()

    assert _refusal(refused) == reference


@BOUND_KINDS
def test_local_http_keeps_the_plain_binder_name_without_secure(kind):
    with override_settings(ENV_TYPE="local"):
        bound = BoundCode(kind)
        redeemed = _post_redeem(
            bound.code, kind, cookies={bound.plain_name: bound.binder}
        )

    assert bound.cookie_name == bound.plain_name
    assert bound.host_name not in bound.response.cookies
    assert not bound.morsel["secure"]
    assert bound.morsel["path"] == "/"
    assert redeemed.status_code == 200, redeemed.content
    cleared = redeemed.cookies[bound.plain_name]
    assert cleared.value == ""
    assert cleared["path"] == "/"
    assert not cleared["secure"]
    assert str(cleared["max-age"]) == "0"
