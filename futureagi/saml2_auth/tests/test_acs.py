from __future__ import annotations

import hashlib

import pytest
from django.urls import reverse

from accounts.models.auth_token import AuthToken
from saml2_auth.tests.conftest import (
    bound_attempt,
    complete,
    parse_bound_attempt,
    post_acs,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def test_b_only_user_via_a_idp_denied_signed(
    api_client, idp_a, saml_tenants, signed_a_response
):
    """AC-ACS-02: an attempt initiated by a2's client, followed by an A-signed
    assertion naming b_only, must be denied with no credential for b_only.

    The browser-bound flow must still reject the cross-tenant assertion at
    completion, after its candidate is claimed.
    """

    attempt = bound_attempt(api_client, email=saml_tenants.a2.email)
    candidate_key = post_acs(
        api_client,
        attempt.relay,
        signed_a_response(
            request_id=attempt.request_id, email=saml_tenants.b_only.email
        ),
    )
    response = complete(api_client, candidate_key)

    assert "sso_token" not in response["Location"]
    assert not AuthToken.no_workspace_objects.filter(
        user=saml_tenants.b_only
    ).exists(), "A-signed assertion naming a B-only user minted an A credential"


def test_staff_saml_admin_access_requires_explicit_login_and_trusted_idp(
    api_client, idp_a, saml_tenants, signed_a_response, settings
):
    staff = saml_tenants.a2
    staff.is_staff = True
    staff.save(update_fields=["is_staff"])
    settings.DJANGO_ADMIN_SAML_IDP = str(idp_a.id)
    settings.DJANGO_ADMIN_SAML_METADATA_SHA256 = hashlib.sha256(
        idp_a.meta.encode()
    ).hexdigest()
    index = reverse("admin:index")

    def finish(attempt):
        candidate_key = post_acs(
            api_client,
            attempt.relay,
            signed_a_response(request_id=attempt.request_id, email=staff.email),
        )
        return complete(api_client, candidate_key)

    product = finish(bound_attempt(api_client, email=staff.email))
    assert "sso_token" in product["Location"]
    assert api_client.get(index)["Location"].startswith(reverse("admin:login"))

    login_url = reverse("admin-saml-login")
    count = AuthToken.no_workspace_objects.filter(user=staff).count()
    start = api_client.post(login_url, {"email": staff.email})
    assert start.status_code == 302
    response = finish(parse_bound_attempt(start, start["Location"]))
    assert response.status_code == 302
    assert response["Location"] == index
    assert AuthToken.no_workspace_objects.filter(user=staff).count() == count
    assert api_client.get(index).status_code == 200
    product_request = api_client.get("/accounts/user-info/").wsgi_request
    assert not product_request.user.is_authenticated
    assert api_client.get(index).status_code == 200

    settings.DJANGO_ADMIN_SAML_METADATA_SHA256 = "0" * 64
    settings.DJANGO_ADMIN_REQUIRE_2FA = False
    assert api_client.get(index)["Location"].startswith(reverse("admin:login"))
    assert api_client.post(login_url, {"email": staff.email}).status_code == 400
