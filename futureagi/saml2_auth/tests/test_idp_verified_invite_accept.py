"""A sign-in through an identity provider accepts the pending invites to the
account's address only when the provider asserts, for that request, that the
address is verified, and it is the account's (``sign_in_proves_mailbox``).

- GitHub: the primary, verified address of ``/user/emails``.
- Microsoft: nothing, whatever the token claims (``xms_edov`` included): the
  invite is accepted through the link mailed to the address.
- SAML: an ``email`` attribute in the assertion of the identity provider an
  organization admin configured, for that organization's invites only; a
  subject alone, nothing.

Every identity here is synthetic; no provider is contacted.
"""

import pytest
from rest_framework.test import APIClient

from accounts.models.auth_token import (
    AUTH_ORIGIN_GITHUB,
    AUTH_ORIGIN_MICROSOFT,
    AuthToken,
    AuthTokenType,
)
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import User
from accounts.models.webauthn_credential import WebAuthnCredential
from saml2_auth.models import MicrosoftIdentityLink
from saml2_auth.services import accept_invites_for_saml_sign_in
from tfc.constants.levels import Level

GITHUB_CALLBACK = "/saml2_auth/github/callback/"
MICROSOFT_CALLBACK = "/saml2_auth/microsoft/callback/"
DIRECTORY_ID = "00000000-0000-4000-8000-00000000a11c"
OBJECT_ID = "00000000-0000-4000-8000-00000000b0b0"


class _Answer:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


def _pending_invite_elsewhere(user, name="Synthetic Inviting Org"):
    """A pending org Admin invite to a new organization for ``user``, with
    the inactive organization row its dual write leaves."""
    inviting = Organization.objects.create(name=name)
    row = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=inviting,
        role="Member",
        level=Level.MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=inviting,
        target_email=user.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        sent_by_org_admin=True,
    )
    return row, invite


def _assert_accepted(row, invite, user):
    row.refresh_from_db()
    invite.refresh_from_db()
    assert row.is_active is True
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == user.id


def _assert_pending(row, invite):
    row.refresh_from_db()
    invite.refresh_from_db()
    assert row.is_active is False
    assert invite.status == InviteStatus.PENDING
    assert invite.accepted_by_id is None


def _enrol_second_factor(user, factor):
    """A confirmed TOTP device, or one passkey, on ``user`` (synthetic)."""
    if factor == "totp":
        UserTOTPDevice.objects.create(
            user=user, confirmed=True, secret_encrypted="synthetic-totp-fixture"
        )
    else:
        WebAuthnCredential.objects.create(
            user=user,
            name="Synthetic key",
            credential_id="synthetic-credential-id",
            public_key="synthetic-public-key",
        )
    assert User.objects.get(pk=user.pk).has_2fa_enabled


def _session_origin_of(response, user):
    """The ``auth_origin`` stored for the session the callback issued to
    ``user`` (its one access token)."""
    assert response.status_code == 302, response
    assert "sso_token=" in response["Location"]
    [token] = AuthToken.objects.filter(user=user, auth_type=AuthTokenType.ACCESS.value)
    return token.auth_origin


# =============================================================================
# GitHub
# =============================================================================


def _github_callback(monkeypatch, profile_email, listed):
    """The GitHub callback, with GitHub's answers: ``profile_email`` on
    ``/user`` and ``listed`` on ``/user/emails``."""

    def post(url, *args, **kwargs):
        return _Answer(200, {"access_token": "synthetic-github-access"})

    def get(url, *args, **kwargs):
        if url.endswith("/user/emails"):
            return _Answer(200, listed)
        if url.endswith("/user"):
            return _Answer(
                200, {"email": profile_email, "name": "Synthetic", "login": "s"}
            )
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr("saml2_auth.views.requests.post", post)
    monkeypatch.setattr("saml2_auth.views.requests.get", get)
    return APIClient().get(GITHUB_CALLBACK, {"code": "synthetic-code"})


@pytest.mark.django_db
def test_a_github_primary_verified_address_accepts_the_invite(monkeypatch, user):
    row, invite = _pending_invite_elsewhere(user)

    response = _github_callback(
        monkeypatch,
        user.email,
        [{"email": user.email.upper(), "primary": True, "verified": True}],
    )

    assert _session_origin_of(response, user) == AUTH_ORIGIN_GITHUB
    _assert_accepted(row, invite, user)


@pytest.mark.django_db
@pytest.mark.parametrize("factor", ["totp", "passkey"])
def test_a_github_sign_in_with_a_second_factor_leaves_the_invite_pending(
    monkeypatch, user, factor
):
    """The same primary, verified address, by an account with a second
    factor enrolled: the sign-in asks for no factor, so it accepts nothing.
    The invite stays pending and its row off, for an accept after the
    factor (``session_may_accept_invite``)."""
    _enrol_second_factor(user, factor)
    row, invite = _pending_invite_elsewhere(user)

    response = _github_callback(
        monkeypatch,
        user.email,
        [{"email": user.email, "primary": True, "verified": True}],
    )

    assert _session_origin_of(response, user) == AUTH_ORIGIN_GITHUB
    _assert_pending(row, invite)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "listed",
    [
        [{"email": "OWN", "primary": True, "verified": False}],
        [{"email": "OWN", "primary": False, "verified": True}],
        [{"email": "someone.else@example.com", "primary": True, "verified": True}],
        [],
    ],
    ids=["unverified", "not_primary", "another_address", "none_listed"],
)
def test_a_github_sign_in_without_its_verified_primary_leaves_the_invite_pending(
    monkeypatch, user, listed
):
    """Signed in with the profile address, but GitHub lists it as no
    primary, verified address of the user: no accept."""
    row, invite = _pending_invite_elsewhere(user)
    listed = [
        {**entry, "email": user.email if entry["email"] == "OWN" else entry["email"]}
        for entry in listed
    ]

    response = _github_callback(monkeypatch, user.email, listed)

    assert _session_origin_of(response, user) == AUTH_ORIGIN_GITHUB
    _assert_pending(row, invite)


# =============================================================================
# Microsoft
# =============================================================================


def _microsoft_callback(monkeypatch, user, claims):
    """The Microsoft callback of an account linked to the (directory, object)
    pair, with ``claims`` in the verified ID token."""
    MicrosoftIdentityLink.objects.create(
        user=user, tenant_id=DIRECTORY_ID, object_id=OBJECT_ID
    )

    def post(url, *args, **kwargs):
        return _Answer(
            200,
            {"access_token": "synthetic-ms-access", "id_token": "synthetic-id"},
        )

    monkeypatch.setattr("saml2_auth.views.requests.post", post)
    monkeypatch.setattr(
        "saml2_auth.views.verify_microsoft_id_token",
        lambda token, client_id: {"tid": DIRECTORY_ID, "oid": OBJECT_ID, **claims},
    )
    return APIClient().get(MICROSOFT_CALLBACK, {"code": "synthetic-code"})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "claims",
    [
        {"email": "OWN", "xms_edov": True},
        {"email": "OWN"},
        {"email": "OWN", "xms_edov": False},
        {"preferred_username": "OWN", "xms_edov": True},
        {"email": "someone.else@example.com", "xms_edov": True},
    ],
    ids=[
        "domain_owner_claim",
        "no_claim",
        "claim_false",
        "sign_in_name_only",
        "another_address",
    ],
)
def test_a_microsoft_sign_in_leaves_the_invite_pending(monkeypatch, user, claims):
    """A Microsoft sign-in accepts no invite by itself, even with the
    account's own address in the email claim and ``xms_edov`` true: that
    claim says the directory owns the domain, not that the mailbox is the
    signer's. The session is still a Microsoft one, so the link mailed to
    the address accepts under it."""
    row, invite = _pending_invite_elsewhere(user)
    claims = {
        key: user.email if value == "OWN" else value for key, value in claims.items()
    }

    response = _microsoft_callback(monkeypatch, user, claims)

    assert _session_origin_of(response, user) == AUTH_ORIGIN_MICROSOFT
    _assert_pending(row, invite)


# =============================================================================
# SAML
# =============================================================================


@pytest.mark.django_db
def test_a_saml_email_assertion_accepts_only_its_own_organizations_invite(user):
    """The provider an admin of organization A configured asserts the
    account's address: A's pending invite is accepted. Organization B's
    invite to the same address stays pending, its row off: A's provider
    speaks for A only, and B's invite is accepted through B's own link.
    (Before, the assertion accepted every organization's invite.)"""
    own_row, own_invite = _pending_invite_elsewhere(user, name="Synthetic A")
    other_row, other_invite = _pending_invite_elsewhere(user, name="Synthetic B")

    accept_invites_for_saml_sign_in(
        user, {"email": [f" {user.email.upper()} "]}, own_invite.organization
    )

    _assert_accepted(own_row, own_invite, user)
    _assert_pending(other_row, other_invite)


@pytest.mark.django_db
@pytest.mark.parametrize("factor", ["totp", "passkey"])
def test_a_saml_sign_in_with_a_second_factor_leaves_the_invite_pending(user, factor):
    """The provider of the invite's own organization asserts the account's
    address, for an account with a second factor enrolled: SAML asks for no
    factor, so it accepts nothing. The invite stays pending and its row
    off, for an accept after the factor (``session_may_accept_invite``).
    The account is read fresh, as the sign-in resolves it."""
    _enrol_second_factor(user, factor)
    row, invite = _pending_invite_elsewhere(user)

    accept_invites_for_saml_sign_in(
        User.objects.get(pk=user.pk), {"email": [user.email]}, invite.organization
    )

    _assert_pending(row, invite)


@pytest.mark.django_db
def test_a_saml_email_assertion_of_one_organization_accepts_no_other(user):
    """Only another organization's invite is pending: the assertion of
    organization A's provider accepts nothing."""
    provider_org = Organization.objects.create(name="Synthetic Provider Org")
    row, invite = _pending_invite_elsewhere(user)

    accept_invites_for_saml_sign_in(user, {"email": [user.email]}, provider_org)

    _assert_pending(row, invite)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "identity",
    [{}, {"email": []}, {"email": [""]}, {"email": ["someone.else@example.com"]}],
    ids=["subject_only", "empty_attribute", "blank", "another_address"],
)
def test_a_saml_sign_in_without_the_accounts_email_leaves_the_invite_pending(
    user, identity
):
    """A subject (NameID) alone asserts no address, and an asserted address
    that is not the account's shows nothing about it: no accept, even for
    the provider's own organization."""
    row, invite = _pending_invite_elsewhere(user)

    accept_invites_for_saml_sign_in(user, identity, invite.organization)

    _assert_pending(row, invite)
