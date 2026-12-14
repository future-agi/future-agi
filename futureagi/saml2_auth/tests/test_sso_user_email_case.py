"""resolve_sso_user matches existing accounts by email, ignoring case."""

from __future__ import annotations

from types import SimpleNamespace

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


def _invitee(email):
    """A pending invitee row: inactive, never activated, invited by someone."""
    org = Organization.objects.create(name="Synthetic Invite Org")
    inviter = User.objects.create_user(
        email=f"inviter.{org.pk}@example.test",
        name="Inviter",
        password="synthetic-password",
        organization=org,
    )
    return User.objects.create(
        email=email,
        name="Invitee",
        organization=org,
        is_active=False,
        invited_by=inviter,
    )


def test_inactive_invitee_row_with_other_case_does_not_block_sign_in():
    user = _user("invite.case@example.test")
    _invitee("Invite.Case@example.test")

    found, _next_url, new_org = views.resolve_sso_user(
        "invite.case@example.test", "Synthetic", None, "sso"
    )

    assert found.pk == user.pk
    assert new_org == "false"


def test_inactive_invitee_row_alone_still_refuses_as_inactive():
    _invitee("Only.Invitee@example.test")

    with pytest.raises(views.OAuthDenied) as denied:
        views.resolve_sso_user("only.invitee@example.test", "Synthetic", None, "sso")

    assert denied.value.reason == "account_inactive"


@pytest.mark.parametrize("email", ["", "   ", None, "k\N{KELVIN SIGN}@example.test"])
def test_empty_or_non_ascii_email_is_refused(email):
    with pytest.raises(views.OAuthDenied) as denied:
        views.resolve_sso_user(email, "Synthetic", None, "sso")

    assert denied.value.reason == "account_ambiguous"
    assert not User.objects.filter(name="Synthetic").exists()


LONG_S_EMAIL = "\N{LATIN SMALL LETTER LONG S}am@corp.example"


def test_stored_non_ascii_row_is_never_matched_to_ascii_email():
    _user(LONG_S_EMAIL)

    assert views.match_sso_account("sam@corp.example") is None


def test_ascii_row_wins_over_stored_non_ascii_lookalike():
    _user(LONG_S_EMAIL)
    ascii_user = _user("sam@corp.example")

    found = views.match_sso_account("sam@corp.example")

    assert found.pk == ascii_user.pk


def _microsoft_lookup(monkeypatch, email):
    monkeypatch.setattr(views, "_microsoft_domain_proven", lambda *args: True)
    return views._microsoft_email({"email": email}, object(), object())


def test_microsoft_mixed_case_email_finds_existing_account(monkeypatch):
    user = _user("ms.case@example.test")

    email, found = _microsoft_lookup(monkeypatch, "MS.Case@Example.Test")

    assert email == "MS.Case@Example.Test"
    assert found.pk == user.pk


def test_microsoft_inactive_invitee_row_does_not_block_sign_in(monkeypatch):
    user = _user("ms.invite@example.test")
    _invitee("Ms.Invite@example.test")

    _email, found = _microsoft_lookup(monkeypatch, "ms.invite@example.test")

    assert found.pk == user.pk


def test_microsoft_non_ascii_candidate_is_never_matched(monkeypatch):
    _user("kk@example.test")
    monkeypatch.setattr(views, "_microsoft_domain_proven", lambda *args: True)
    no_graph_addresses = SimpleNamespace(get=dict)

    email, found = views._microsoft_email(
        {"email": "k\N{KELVIN SIGN}@example.test"}, no_graph_addresses, object()
    )

    assert (email, found) == (None, None)


def test_microsoft_ascii_candidate_after_a_non_ascii_one_is_used(monkeypatch):
    user = _user("ms.next@example.test")
    monkeypatch.setattr(views, "_microsoft_domain_proven", lambda *args: True)
    claims = {
        "email": "k\N{KELVIN SIGN}@example.test",
        "preferred_username": "ms.next@example.test",
    }

    email, found = views._microsoft_email(claims, object(), object())

    assert email == "ms.next@example.test"
    assert found.pk == user.pk


def test_microsoft_accounts_differing_only_by_case_are_refused(monkeypatch):
    _user("ms.dup@example.test")
    _user("Ms.Dup@example.test")

    with pytest.raises(views.OAuthDenied) as denied:
        _microsoft_lookup(monkeypatch, "MS.DUP@example.test")

    assert denied.value.reason == "account_ambiguous"
