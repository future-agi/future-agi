"""resolve_sso_user matches existing accounts by email, ignoring case."""

from __future__ import annotations

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from saml2_auth import views

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def _no_analytics(monkeypatch):
    monkeypatch.setattr(views, "get_mixpanel_properties", lambda **kwargs: {})
    monkeypatch.setattr(views, "track_mixpanel_event", lambda *args: None)


def _user(email):
    org = Organization.objects.create(name="Synthetic Case Org")
    return User.objects.create_user(
        email=email, name="Synthetic", password="synthetic-password", organization=org
    )


def test_mixed_case_provider_email_finds_existing_account():
    user = _user("case.user@example.test")

    found, _next_url, new_org = views.resolve_sso_user(
        "Case.User@Example.Test", "Synthetic", None, "sso"
    )

    assert found.pk == user.pk
    assert new_org == "false"


def test_mixed_case_stored_email_is_found_by_lowercase_provider_email():
    user = _user("Stored.Case@example.test")

    found, _next_url, new_org = views.resolve_sso_user(
        "stored.case@example.test", "Synthetic", None, "sso"
    )

    assert found.pk == user.pk
    assert new_org == "false"


def test_accounts_differing_only_by_case_are_refused():
    _user("dup.case@example.test")
    _user("Dup.Case@example.test")

    with pytest.raises(views.OAuthDenied) as denied:
        views.resolve_sso_user("DUP.CASE@example.test", "Synthetic", None, "sso")

    assert denied.value.reason == "account_ambiguous"
    assert User.objects.filter(email__iexact="dup.case@example.test").count() == 2


def _microsoft_lookup(monkeypatch, email):
    monkeypatch.setattr(views, "_microsoft_domain_proven", lambda *args: True)
    return views._microsoft_email({"email": email}, object(), object())


def test_microsoft_mixed_case_email_finds_existing_account(monkeypatch):
    user = _user("ms.case@example.test")

    email, found = _microsoft_lookup(monkeypatch, "MS.Case@Example.Test")

    assert email == "MS.Case@Example.Test"
    assert found.pk == user.pk


def test_microsoft_accounts_differing_only_by_case_are_refused(monkeypatch):
    _user("ms.dup@example.test")
    _user("Ms.Dup@example.test")

    with pytest.raises(views.OAuthDenied) as denied:
        _microsoft_lookup(monkeypatch, "MS.DUP@example.test")

    assert denied.value.reason == "account_ambiguous"
