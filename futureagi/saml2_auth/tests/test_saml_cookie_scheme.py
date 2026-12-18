"""The SAML binder cookie follows the API's address scheme, path prefix, and mode."""

from __future__ import annotations

import pytest
from django.test import override_settings

from accounts.services.handoff_exchange import (
    BINDER_COOKIE_HOST_PREFIX,
    BINDER_COOKIE_PREFIX,
    binder_cookie_name,
)
from saml2_auth.oauth_state import (
    SAML_BINDER_COOKIE_PREFIX,
    SAML_BINDER_COOKIE_PREFIX_SECURE,
    saml_binder_cookie_prefix,
)
from saml2_auth.tests.conftest import bound_attempt, complete, post_acs

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _binder(response):
    prefix = saml_binder_cookie_prefix()
    names = [name for name in response.cookies if name.startswith(prefix)]
    assert len(names) == 1
    return names[0], response.cookies[names[0]]


@pytest.mark.parametrize(
    ("base_url", "secure", "expected_prefix"),
    [
        ("http://selfhost.example.test", False, SAML_BINDER_COOKIE_PREFIX),
        ("https://selfhost.example.test", True, SAML_BINDER_COOKIE_PREFIX_SECURE),
        ("https://selfhost.example.test/api", True, SAML_BINDER_COOKIE_PREFIX_SECURE),
    ],
)
def test_binder_cookie_scheme_prefix_and_round_trip(
    api_client,
    idp_a,
    saml_tenants,
    signed_a_response,
    base_url,
    secure,
    expected_prefix,
):
    with override_settings(BASE_URL=base_url, ENV_TYPE="production"):
        attempt = bound_attempt(api_client, email=saml_tenants.a1.email)
        name, cookie = _binder(attempt.response)

        assert name.startswith(expected_prefix)
        assert bool(cookie["secure"]) is secure
        assert cookie["path"] == "/"

        candidate_key = post_acs(
            api_client,
            attempt.relay,
            signed_a_response(
                request_id=attempt.request_id, email=saml_tenants.a1.email
            ),
        )
        completion = complete(api_client, candidate_key)
        assert completion.status_code == 302
        location = completion["Location"]
        assert "sso_code=" in location
        assert "sso_token=" not in location
        from urllib.parse import parse_qs, urlparse

        parsed_location = urlparse(location)
        assert "sso_code" not in parse_qs(parsed_location.query)
        sso_code = parse_qs(parsed_location.fragment)["sso_code"][0]
        handoff_cookie_name = binder_cookie_name(sso_code)
        expected_handoff_prefix = (
            f"{BINDER_COOKIE_HOST_PREFIX}{BINDER_COOKIE_PREFIX}"
            if secure
            else BINDER_COOKIE_PREFIX
        )
        assert handoff_cookie_name.startswith(expected_handoff_prefix)
        assert handoff_cookie_name in completion.cookies
        assert bool(completion.cookies[handoff_cookie_name]["secure"]) is secure
    cleared = completion.cookies[name]
    assert cleared["path"] == "/"
    assert cleared["max-age"] == 0


@pytest.mark.parametrize(
    ("base_url", "active_prefix", "other_prefix"),
    [
        (
            "https://selfhost.example.test",
            SAML_BINDER_COOKIE_PREFIX_SECURE,
            SAML_BINDER_COOKIE_PREFIX,
        ),
        (
            "http://selfhost.example.test",
            SAML_BINDER_COOKIE_PREFIX,
            SAML_BINDER_COOKIE_PREFIX_SECURE,
        ),
    ],
)
def test_binder_capacity_counts_only_same_mode_cookies(
    api_client, idp_a, saml_tenants, base_url, active_prefix, other_prefix
):
    with override_settings(BASE_URL=base_url, SAML_MAX_PENDING_COOKIES_PER_BROWSER=2):
        # Opposite-mode cookies must not consume capacity in the active mode.
        api_client.cookies[f"{other_prefix}1111111111111111"] = "other-mode-1"
        api_client.cookies[f"{other_prefix}2222222222222222"] = "other-mode-2"

        first = bound_attempt(api_client, email=saml_tenants.a1.email)
        second = bound_attempt(api_client, email=saml_tenants.a1.email)
        assert first.binder_cookie.startswith(active_prefix)
        assert second.binder_cookie.startswith(active_prefix)

        # Two live same-mode binders now fill capacity; a third start is denied.
        third = api_client.get(
            "/saml2_auth/idp-login/", {"email": saml_tenants.a1.email}
        )

    assert third.status_code == 400
    assert not [name for name in third.cookies if name.startswith(active_prefix)]


@pytest.mark.parametrize(
    ("base_url", "expected_prefix"),
    [
        ("http://selfhost.example.test", SAML_BINDER_COOKIE_PREFIX),
        ("https://selfhost.example.test", SAML_BINDER_COOKIE_PREFIX_SECURE),
    ],
)
def test_stale_binder_cookie_is_deleted_while_live_binder_is_kept(
    api_client, idp_a, saml_tenants, base_url, expected_prefix
):
    with override_settings(BASE_URL=base_url):
        live = bound_attempt(api_client, email=saml_tenants.a1.email)
        stale = f"{expected_prefix}not-a-real-id"
        api_client.cookies[stale] = "synthetic-value"

        response = api_client.get(
            "/saml2_auth/idp-login/", {"email": saml_tenants.a1.email}
        )

    assert response.status_code == 200
    cleared = response.cookies[stale]
    assert cleared["path"] == "/"
    assert cleared["max-age"] == 0
    assert live.binder_cookie not in response.cookies
