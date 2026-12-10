"""The SAML binder cookie follows the API's address scheme and path prefix."""

from __future__ import annotations

import pytest
from django.test import override_settings

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _binder(response):
    names = [name for name in response.cookies if name.startswith("fai_saml_b_")]
    assert len(names) == 1
    return response.cookies[names[0]]


@pytest.mark.parametrize(
    ("base_url", "secure"),
    [
        ("http://selfhost.example.test", False),
        ("https://selfhost.example.test", True),
    ],
)
def test_binder_cookie_secure_follows_base_url_scheme(
    api_client, idp_a, saml_tenants, base_url, secure
):
    with override_settings(BASE_URL=base_url, ENV_TYPE="production"):
        response = api_client.get(
            "/saml2_auth/idp-login/", {"email": saml_tenants.a1.email}
        )

    assert response.status_code == 200
    assert bool(_binder(response)["secure"]) is secure


def test_binder_cookie_path_works_under_a_path_prefix(
    api_client, idp_a, saml_tenants
):
    with override_settings(BASE_URL="https://selfhost.example.test/api"):
        response = api_client.get(
            "/saml2_auth/idp-login/", {"email": saml_tenants.a1.email}
        )

    assert _binder(response)["path"] == "/"


def test_stale_binder_cookie_is_cleared_on_its_own_path(
    api_client, idp_a, saml_tenants
):
    stale = "fai_saml_b_not-a-real-id"
    api_client.cookies[stale] = "synthetic-value"

    response = api_client.get(
        "/saml2_auth/idp-login/", {"email": saml_tenants.a1.email}
    )

    cleared = response.cookies[stale]
    assert cleared["path"] == "/"
    assert cleared["max-age"] == 0
