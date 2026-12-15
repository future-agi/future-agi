"""Tests for ASCII local-part enforcement at sign-up and ASCII-only SAML account matching."""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.views import signup as signup_views
from saml2_auth import services as saml_services

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _make_user(email: str, *, is_active: bool = True) -> User:
    org = Organization.objects.create(name=f"Org {email}")
    user = User.objects.create_user(
        email=email,
        name="Test User",
        password="synthetic-password-123!",
        organization=org,
    )
    if not is_active:
        user.is_active = False
        user.save(update_fields=["is_active"])
    return user


def test_public_signup_refuses_non_ascii_local_part(monkeypatch):
    """Public sign-up rejects addresses with non-ASCII local parts before any lookup."""
    monkeypatch.setattr(signup_views, "verify_recaptcha", lambda *a, **kw: True)
    monkeypatch.setattr(signup_views, "_signup_rate_limit_enabled", lambda: False)

    client = APIClient()
    long_s_email = "\u017fam@example.test"
    response = client.post(
        "/accounts/signup/",
        {
            "email": long_s_email,
            "full_name": "Sam Test",
            "company_name": "Example Corp",
            "password": "StrongPassword123!",
        },
        format="json",
    )

    assert response.status_code == 400
    assert not User.objects.filter(email=long_s_email).exists()


def test_public_signup_mixed_case_legacy_account_blocks_duplicate(monkeypatch):
    """A mixed-case legacy account prevents creating a lower-case duplicate account."""
    monkeypatch.setattr(signup_views, "verify_recaptcha", lambda *a, **kw: True)
    monkeypatch.setattr(signup_views, "_signup_rate_limit_enabled", lambda: False)
    _make_user("Sam.Legacy@example.test")

    client = APIClient()
    response = client.post(
        "/accounts/signup/",
        {
            "email": "sam.legacy@example.test",
            "full_name": "Sam Legacy",
            "company_name": "Example Corp",
            "password": "StrongPassword123!",
        },
        format="json",
    )

    assert response.status_code == 200
    assert User.objects.filter(email__iexact="sam.legacy@example.test").count() == 1


def test_saml_resolve_login_user_matches_plain_ascii_only():
    """resolve_login_user ignores non-ASCII look-alikes and refuses ambiguous ASCII matches."""
    lookalike = _make_user("\u017fam@corp.example")
    assert saml_services.resolve_login_user("sam@corp.example") is None
    assert saml_services.resolve_login_user("\u017fam@corp.example") is None

    real = _make_user("sam@corp.example")
    assert saml_services.resolve_login_user("SAM@corp.example").pk == real.pk

    # Two ASCII accounts differing only by case must be refused as ambiguous.
    _make_user("Sam@corp.example")
    assert saml_services.resolve_login_user("sam@corp.example") is None
    assert lookalike.pk != real.pk


def test_saml_resolve_assertion_user_matches_plain_ascii_only():
    """resolve_assertion_user ignores non-ASCII look-alikes and refuses ambiguous ASCII matches."""
    _make_user("\u017fam.acs@corp.example")

    with pytest.raises(saml_services.SamlDenied) as denied:
        saml_services.resolve_assertion_user({"email": ["sam.acs@corp.example"]}, None)
    assert denied.value.reason == "identity_missing"

    with pytest.raises(saml_services.SamlDenied) as denied_non_ascii:
        saml_services.resolve_assertion_user(
            {"email": ["\u017fam.acs@corp.example"]}, None
        )
    assert denied_non_ascii.value.reason == "identity_missing"

    real = _make_user("sam.acs@corp.example")
    resolved = saml_services.resolve_assertion_user(
        {"email": ["SAM.ACS@corp.example"]}, None
    )
    assert resolved.pk == real.pk

    _make_user("Sam.Acs@corp.example")
    with pytest.raises(saml_services.SamlDenied) as denied_ambiguous:
        saml_services.resolve_assertion_user({"email": ["sam.acs@corp.example"]}, None)
    assert denied_ambiguous.value.reason == "identity_missing"
