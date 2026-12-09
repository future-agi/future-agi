"""SAML_LOGIN_ENABLED is an ops kill switch for initiation, ACS and completion.

It defaults to on (see tfc/tests/test_settings_env.py), so tenant-scoped SAML
keeps working for organizations that already use it; switching it off refuses
every step without issuing a credential.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import override_settings

from accounts.authentication import decrypt_message
from accounts.models.auth_token import AuthToken
from accounts.services.handoff_exchange import (
    KIND_SAML,
    HandoffRefused,
    binder_cookie_name,
    redeem,
)
from saml2_auth.tests.conftest import bound_attempt, complete, post_acs

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _signed_login(api_client, saml_tenants, signed_a_response):
    attempt = bound_attempt(api_client, email=saml_tenants.a1.email)
    payload = signed_a_response(
        request_id=attempt.request_id, email=saml_tenants.a1.email
    )
    return attempt, payload


def test_tenant_login_completes_while_the_switch_is_on(
    api_client, idp_a, saml_tenants, signed_a_response
):
    attempt, payload = _signed_login(api_client, saml_tenants, signed_a_response)

    response = complete(api_client, post_acs(api_client, attempt.relay, payload))

    # The login hands off a one-time code (kind saml), never the session, and
    # binds it to this browser with a cookie on the same response; the code
    # redeems once, with that binder, to the credential minted for this user.
    location = response["Location"]
    assert "sso_token" not in location
    query = parse_qs(urlsplit(location).query)
    assert query.get("kind") == [KIND_SAML], location
    assert len(query.get("code", [])) == 1, location
    code = query["code"][0]
    binder = response.cookies[binder_cookie_name(code)].value
    handoff = redeem(code, KIND_SAML, binder=binder)
    assert handoff["refresh"] is None
    with pytest.raises(HandoffRefused):
        redeem(code, KIND_SAML, binder=binder)
    session = decrypt_message(handoff["access"])
    assert session["user_id"] == str(saml_tenants.a1.id)
    assert AuthToken.no_workspace_objects.filter(
        id=session["id"], user=saml_tenants.a1, is_active=True
    ).exists()


@override_settings(SAML_LOGIN_ENABLED=False)
def test_switched_off_initiation_is_refused(api_client, idp_a, saml_tenants):
    response = api_client.get(
        "/saml2_auth/idp-login/", {"email": saml_tenants.a1.email}
    )

    assert response.status_code == 400
    assert not [name for name in response.cookies if name.startswith("fai_saml_b_")]


def test_switched_off_acs_is_refused(
    api_client, idp_a, saml_tenants, signed_a_response
):
    attempt, payload = _signed_login(api_client, saml_tenants, signed_a_response)

    with override_settings(SAML_LOGIN_ENABLED=False):
        response = api_client.post(
            "/saml2_auth/acs/", {"RelayState": attempt.relay, "SAMLResponse": payload}
        )

    assert response.status_code == 302
    assert "denied=true" in response["Location"]


def test_switching_off_after_acs_refuses_completion(
    api_client, idp_a, saml_tenants, signed_a_response
):
    attempt, payload = _signed_login(api_client, saml_tenants, signed_a_response)
    candidate_key = post_acs(api_client, attempt.relay, payload)
    tokens_before = AuthToken.no_workspace_objects.filter(user=saml_tenants.a1).count()

    with override_settings(SAML_LOGIN_ENABLED=False):
        response = complete(api_client, candidate_key)

    assert "sso_token" not in response["Location"]
    assert "denied=true" in response["Location"]
    assert (
        AuthToken.no_workspace_objects.filter(user=saml_tenants.a1).count()
        == tokens_before
    )
