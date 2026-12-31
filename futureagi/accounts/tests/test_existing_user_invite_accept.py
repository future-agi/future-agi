"""Tests for explicit invite acceptance by existing active users."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.invite_tokens import make_existing_user_invite_token
from accounts.models.auth_token import SOS_ORIGIN, AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import (
    ACCEPT_LINK_RELEASE_MIGRATION,
    issue_tokens,
)
from accounts.utils import build_existing_user_invite_accept_link, send_invite_email
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _make_org_with_workspace(prefix: str):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(
        name=f"{prefix}-org-{suffix}",
        display_name=f"{prefix} Org {suffix}",
    )
    ws = Workspace.objects.create(
        organization=org,
        name=f"{prefix}-ws-{suffix}",
        is_default=True,
    )
    return org, ws


def _make_active_user(org, ws, *, prefix: str, level: int = Level.MEMBER):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"{prefix}-{suffix}@example.com",
        password="StrongPassword123!",
        name=f"{prefix.title()} User",
        organization=org,
        organization_role=Level.to_org_string(level),
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=Level.to_org_string(level),
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role=Level.to_ws_role(
            Level.WORKSPACE_ADMIN if level >= Level.ADMIN else Level.WORKSPACE_MEMBER
        ),
        level=Level.WORKSPACE_ADMIN if level >= Level.ADMIN else Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    return user


def _bearer_client(access_token: str) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client


def _sign_in_era_invite(
    invitee,
    organization,
    workspace,
    inviter,
    *,
    sent=timedelta(days=1),
    updated=timedelta(minutes=5),
    installed=timedelta(days=30),
):
    """An invite sent, on a server installed and updated, so long ago."""
    recorded = MigrationRecorder.Migration.objects.filter(app="accounts")
    recorded.update(applied=timezone.now() - installed)
    recorded.filter(name=ACCEPT_LINK_RELEASE_MIGRATION).update(
        applied=timezone.now() - updated
    )
    sent_at = timezone.now() - sent
    waiting = OrganizationMembership.no_workspace_objects.create(
        user=invitee,
        organization=organization,
        role=Level.to_org_string(Level.MEMBER),
        level=Level.MEMBER,
        invited_by=inviter,
        is_active=False,
    )
    OrganizationMembership.no_workspace_objects.filter(pk=waiting.pk).update(
        updated_at=sent_at
    )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=invitee.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=invitee,
    )
    OrganizationInvite.objects.filter(pk=invite.pk).update(created_at=sent_at)
    invite.refresh_from_db()
    return invite


def _is_member(user, organization):
    return OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization, is_active=True
    ).exists()


def test_accept_link_release_migration_exists():
    recorded = MigrationLoader(connection).disk_migrations
    assert ("accounts", ACCEPT_LINK_RELEASE_MIGRATION) in recorded


def test_signing_in_joins_when_the_invite_email_asked_to_sign_in():
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)
    invite = _sign_in_era_invite(alice, org_b, ws_b, inviter)

    issue_tokens(alice)

    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert _is_member(alice, org_b)
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=alice, workspace=ws_b, is_active=True, level=Level.WORKSPACE_MEMBER
    ).exists()


def test_signed_in_person_joins_when_the_invite_email_asked_to_sign_in():
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)
    client = _bearer_client(issue_tokens(alice)["access"])
    _sign_in_era_invite(alice, org_b, ws_b, inviter)

    resp = client.get("/accounts/organizations/")

    assert resp.status_code == status.HTTP_200_OK
    listed = {entry["id"] for entry in resp.data["result"]["organizations"]}
    assert listed == {str(org_a.pk), str(org_b.pk)}
    assert _is_member(alice, org_b)


@pytest.mark.parametrize(
    "installed, joins",
    [(timedelta(days=30), True), (timedelta(hours=2, minutes=1), False)],
    ids=["updated server", "new installation"],
)
def test_invite_sent_while_the_update_rolls_out(installed, joins):
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)
    _sign_in_era_invite(
        alice,
        org_b,
        ws_b,
        inviter,
        sent=timedelta(hours=1),
        updated=timedelta(hours=2),
        installed=installed,
    )

    issue_tokens(alice)

    assert _is_member(alice, org_b) is joins


@pytest.mark.parametrize(
    "updated, new_email",
    [(timedelta(hours=2), True), (timedelta(days=1, minutes=1), False)],
    ids=["email with the link", "update is over"],
)
def test_renewed_invite_waits_for_the_accept_link(updated, new_email):
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)
    invite = _sign_in_era_invite(
        alice, org_b, ws_b, inviter, sent=timedelta(days=3), updated=updated
    )
    invite.refresh_expiration()
    if new_email:
        with (
            patch("accounts.utils.email_helper") as mock_mail,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            send_invite_email(alice.email, org_b, inviter, offer=invite)
        assert "invite_link" in mock_mail.call_args.args[2]

    client = _bearer_client(issue_tokens(alice)["access"])
    assert client.get("/accounts/organizations/").status_code == status.HTTP_200_OK

    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not _is_member(alice, org_b)


@pytest.mark.parametrize("caller", ["support session", "API key", "forced in"])
def test_only_the_persons_own_session_joins_from_the_organization_list(caller):
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)
    invite = _sign_in_era_invite(alice, org_b, ws_b, inviter)

    client = APIClient()
    if caller == "support session":
        row = AuthToken.no_workspace_objects.create(
            user=alice,
            auth_type=AuthTokenType.ACCESS.value,
            auth_origin=SOS_ORIGIN,
            last_used_at=timezone.now(),
            is_active=True,
        )
        client = _bearer_client(
            generate_encrypted_message({"user_id": str(alice.pk), "id": str(row.pk)})
        )
    elif caller == "API key":
        key = OrgApiKey.no_workspace_objects.create(
            name="alice-key",
            organization=org_a,
            workspace=ws_a,
            user=alice,
            type="user",
            enabled=True,
        )
        client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    else:
        client.force_authenticate(user=alice)

    resp = client.get("/accounts/organizations/")

    assert resp.status_code == status.HTTP_200_OK, resp.data
    listed = {entry["id"] for entry in resp.data["result"]["organizations"]}
    assert listed == {str(org_a.pk)}
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not _is_member(alice, org_b)


def test_expired_sign_in_invite_and_password_change_join_nothing():
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)
    invite = _sign_in_era_invite(alice, org_b, ws_b, inviter)

    issue_tokens(alice, accept_invites=False)
    assert not _is_member(alice, org_b)

    OrganizationInvite.objects.filter(pk=invite.pk).update(
        created_at=timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS, minutes=1)
    )
    issue_tokens(alice)
    assert not _is_member(alice, org_b)


def test_existing_user_invite_email_uses_accept_existing_link_and_requires_explicit_accept():
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)

    invite = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=alice.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws_b.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=alice,
    )

    with patch("accounts.utils.email_helper") as mock_mail:
        prepared = send_invite_email(
            alice.email, org_b, inviter, prepare_only=True, offer=invite
        )
        assert prepared is not None
        assert prepared.link is None
        prepared.deliver()

    mock_mail.assert_called_once()
    _, template, context, recipients = mock_mail.call_args.args
    assert template == "existing_user_invite.html"
    assert recipients == [alice.email]
    invite_link = context["invite_link"]
    assert "/auth/jwt/invitation/accept-existing/" in invite_link
    token = invite_link.rsplit("/auth/jwt/invitation/accept-existing/", 1)[1]
    assert token

    # Default token issuance (no accept_invites flag) must NOT auto-accept.
    tokens = issue_tokens(alice)
    alice.last_login = timezone.now()
    alice.save(update_fields=["last_login"])
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org_b, is_active=True
    ).exists()

    client = _bearer_client(tokens["access"])

    # Read-only GET /accounts/organizations/ must NOT auto-accept.
    org_list_before = client.get("/accounts/organizations/")
    assert org_list_before.status_code == status.HTTP_200_OK
    org_ids_before = {
        entry["id"] for entry in org_list_before.data["result"]["organizations"]
    }
    assert str(org_a.pk) in org_ids_before
    assert str(org_b.pk) not in org_ids_before
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    # Preview via GET validates the emailed token (even after sign-in updated
    # last_login) without consuming the invite.
    preview_resp = client.get("/accounts/organization/invite/accept/", {"token": token})
    assert preview_resp.status_code == status.HTTP_200_OK
    assert preview_resp.data == {
        "valid": True,
        "invite_id": str(invite.pk),
        "organization_id": str(org_b.pk),
        "org_name": org_b.display_name,
        "email": alice.email,
        "invited_by": inviter.name,
    }
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    # Explicit POST accepts the invite and grants org + workspace memberships.
    accept_resp = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert accept_resp.status_code == status.HTTP_200_OK
    assert accept_resp.data == {
        "accepted": True,
        "invite_id": str(invite.pk),
        "organization_id": str(org_b.pk),
        "org_name": org_b.display_name,
    }

    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org_b, is_active=True, level=Level.MEMBER
    ).exists()
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=alice, workspace=ws_b, is_active=True, level=Level.WORKSPACE_MEMBER
    ).exists()

    # Org-list now includes both orgs.
    org_list_after = client.get("/accounts/organizations/")
    assert org_list_after.status_code == status.HTTP_200_OK
    org_ids_after = {
        entry["id"] for entry in org_list_after.data["result"]["organizations"]
    }
    assert {str(org_a.pk), str(org_b.pk)}.issubset(org_ids_after)

    # Replaying the accepted token is rejected.
    replay_resp = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert replay_resp.status_code == status.HTTP_400_BAD_REQUEST


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    APP_BASE_URL="https://app.example.test",
    CLOUD_DEPLOYMENT="",
    DEFAULT_FROM_EMAIL="noreply@example.test",
    DEFAULT_REPLY_TO_EMAIL="",
)
def test_existing_user_invite_template_renders_accept_link_and_login_fallback():
    org_a, ws_a = _make_org_with_workspace("render-home")
    org_b, ws_b = _make_org_with_workspace("render-second")
    alice = _make_active_user(org_a, ws_a, prefix="render-alice")
    inviter = _make_active_user(org_b, ws_b, prefix="render-owner", level=Level.OWNER)

    invite = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=alice.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws_b.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=alice,
    )

    mail.outbox = []
    with_offer = send_invite_email(
        alice.email, org_b, inviter, prepare_only=True, offer=invite
    )
    assert with_offer is not None
    with_offer.deliver()

    assert len(mail.outbox) == 1
    html_with_offer, _ = mail.outbox[0].alternatives[0]
    expected_prefix = "https://app.example.test/auth/jwt/invitation/accept-existing/"
    assert f'href="{expected_prefix}' in html_with_offer
    assert "Accept invitation" in html_with_offer
    assert 'href="https://app.example.test/auth/jwt/login"' not in html_with_offer

    # Without a pending offer (e.g. workspace added to an existing member),
    # the template falls back to the login button.
    mail.outbox = []
    without_offer = send_invite_email(
        alice.email, org_b, inviter, prepare_only=True, offer=None
    )
    assert without_offer is not None
    without_offer.deliver()

    assert len(mail.outbox) == 1
    html_without_offer, _ = mail.outbox[0].alternatives[0]
    assert 'href="https://app.example.test/auth/jwt/login"' in html_without_offer
    assert "Sign in to join" in html_without_offer
    assert "/auth/jwt/invitation/accept-existing/" not in html_without_offer


def test_send_invite_email_omits_accept_link_for_mismatched_or_non_pending_offer():
    org_a, ws_a = _make_org_with_workspace("guard-home")
    org_b, ws_b = _make_org_with_workspace("guard-second")
    org_c, _ = _make_org_with_workspace("guard-third")
    alice = _make_active_user(org_a, ws_a, prefix="guard-alice")
    bob = _make_active_user(org_a, ws_a, prefix="guard-bob")
    inviter = _make_active_user(org_b, ws_b, prefix="guard-owner", level=Level.OWNER)

    wrong_user_offer = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=alice.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        invited_by=inviter,
        accepted_by=bob,
    )
    wrong_org_offer = OrganizationInvite.objects.create(
        organization=org_c,
        target_email=alice.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        invited_by=inviter,
        accepted_by=alice,
    )
    accepted_offer = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=f"other-{alice.email}",
        status=InviteStatus.ACCEPTED,
        level=Level.MEMBER,
        invited_by=inviter,
        accepted_by=alice,
    )

    for bad_offer in (wrong_user_offer, wrong_org_offer, accepted_offer):
        with patch("accounts.utils.email_helper") as mock_mail:
            prepared = send_invite_email(
                alice.email, org_b, inviter, prepare_only=True, offer=bad_offer
            )
            assert prepared is not None
            prepared.deliver()
        _, template, context, _ = mock_mail.call_args.args
        assert template == "existing_user_invite.html"
        assert "invite_link" not in context


def test_invite_create_resend_login_and_explicit_accept_end_to_end():
    org_a, ws_a = _make_org_with_workspace("flow-home")
    org_b, ws_b = _make_org_with_workspace("flow-second")
    alice = _make_active_user(org_a, ws_a, prefix="flow-alice")
    inviter = _make_active_user(org_b, ws_b, prefix="flow-owner", level=Level.OWNER)

    inviter_tokens = issue_tokens(inviter)
    inviter_client = _bearer_client(inviter_tokens["access"])
    inviter_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {inviter_tokens['access']}",
        HTTP_X_ORGANIZATION_ID=str(org_b.id),
        HTTP_X_WORKSPACE_ID=str(ws_b.id),
    )

    with (
        patch("accounts.utils.email_helper") as mock_mail,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        invite_resp = inviter_client.post(
            "/accounts/organization/invite/",
            {
                "emails": [alice.email],
                "org_level": Level.MEMBER,
                "workspace_access": [
                    {"workspace_id": str(ws_b.id), "level": Level.WORKSPACE_MEMBER}
                ],
            },
            format="json",
        )
    assert invite_resp.status_code == status.HTTP_200_OK, invite_resp.content
    mock_mail.assert_called_once()
    _, template, create_ctx, recipients = mock_mail.call_args.args
    assert template == "existing_user_invite.html"
    assert recipients == [alice.email]
    assert "/auth/jwt/invitation/accept-existing/" in create_ctx["invite_link"]

    invite = OrganizationInvite.objects.get(
        organization=org_b, target_email=alice.email, status=InviteStatus.PENDING
    )

    # Resend also sends the accept-existing link.
    with (
        patch("accounts.utils.email_helper") as mock_resend_mail,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        resend_resp = inviter_client.post(
            "/accounts/organization/invite/resend/",
            {"invite_id": str(invite.id)},
            format="json",
        )
    assert resend_resp.status_code == status.HTTP_200_OK, resend_resp.content
    mock_resend_mail.assert_called_once()
    _, resend_tpl, resend_ctx, _ = mock_resend_mail.call_args.args
    assert resend_tpl == "existing_user_invite.html"
    assert "/auth/jwt/invitation/accept-existing/" in resend_ctx["invite_link"]
    token = resend_ctx["invite_link"].rsplit(
        "/auth/jwt/invitation/accept-existing/", 1
    )[1]

    # Password login via POST /accounts/token/ must leave the invite pending.
    login_resp = APIClient().post(
        "/accounts/token/",
        {"email": alice.email, "password": "StrongPassword123!"},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK, login_resp.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org_b, is_active=True
    ).exists()

    # Using the signed-in session, preview + accept via the link token joins org_b.
    alice_client = _bearer_client(login_resp.json()["access"])
    preview = alice_client.get(
        "/accounts/organization/invite/accept/", {"token": token}
    )
    assert preview.status_code == status.HTTP_200_OK, preview.content
    assert preview.data["valid"] is True
    assert preview.data["organization_id"] == str(org_b.pk)

    accepted = alice_client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert accepted.status_code == status.HTTP_200_OK, accepted.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org_b, is_active=True, level=Level.MEMBER
    ).exists()


def test_orgless_user_login_preserves_pending_invite_for_explicit_accept():
    org_a, ws_a = _make_org_with_workspace("orgless-home")
    org_b, ws_b = _make_org_with_workspace("orgless-second")
    alice = _make_active_user(org_a, ws_a, prefix="orgless-alice")
    inviter = _make_active_user(org_b, ws_b, prefix="orgless-owner", level=Level.OWNER)

    # Alice has no active org memberships (removed from org_a).
    OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org_a
    ).update(is_active=False)

    invite = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=alice.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws_b.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=alice,
    )
    link = build_existing_user_invite_accept_link(alice, invite)
    token = link.rsplit("/auth/jwt/invitation/accept-existing/", 1)[1]

    # Password login returns requires_org_setup=True and leaves invite pending.
    login_resp = APIClient().post(
        "/accounts/token/",
        {"email": alice.email, "password": "StrongPassword123!"},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK, login_resp.content
    login_data = login_resp.json()
    assert login_data.get("requires_org_setup") is True
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    # The issued session can immediately preview and accept the invite.
    client = _bearer_client(login_data["access"])
    preview = client.get("/accounts/organization/invite/accept/", {"token": token})
    assert preview.status_code == status.HTTP_200_OK, preview.content
    assert preview.data["valid"] is True

    accept_resp = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert accept_resp.status_code == status.HTTP_200_OK, accept_resp.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org_b, is_active=True, level=Level.MEMBER
    ).exists()


def test_accept_endpoint_rejects_wrong_user_support_session_cancelled_and_expired():
    org_a, ws_a = _make_org_with_workspace("home")
    org_b, ws_b = _make_org_with_workspace("second")
    alice = _make_active_user(org_a, ws_a, prefix="alice")
    bob = _make_active_user(org_a, ws_a, prefix="bob")
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)

    invite = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=alice.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws_b.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=alice,
    )
    token = make_existing_user_invite_token(alice, invite)

    # Unauthenticated request rejected.
    anon_client = APIClient()
    assert (
        anon_client.post(
            "/accounts/organization/invite/accept/", {"token": token}, format="json"
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )

    # Wrong authenticated user gets 403 mismatch and invite stays pending.
    bob_tokens = issue_tokens(bob)
    bob_client = _bearer_client(bob_tokens["access"])
    mismatch_resp = bob_client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert mismatch_resp.status_code == status.HTTP_403_FORBIDDEN
    assert mismatch_resp.data["code"] == "authenticated_user_mismatch"
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    # Support session cannot accept on the user's behalf.
    sos_row = AuthToken.no_workspace_objects.create(
        user=alice,
        auth_type=AuthTokenType.ACCESS.value,
        auth_origin=SOS_ORIGIN,
        last_used_at=timezone.now(),
        is_active=True,
    )
    sos_access = generate_encrypted_message(
        {"user_id": str(alice.pk), "id": str(sos_row.pk)}
    )
    sos_client = _bearer_client(sos_access)
    sos_resp = sos_client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert sos_resp.status_code == status.HTTP_403_FORBIDDEN
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    # Missing or blank token rejected by runtime request validation.
    alice_tokens = issue_tokens(alice, accept_invites=False)
    alice_client = _bearer_client(alice_tokens["access"])
    missing_resp = alice_client.post(
        "/accounts/organization/invite/accept/", {}, format="json"
    )
    assert missing_resp.status_code == status.HTTP_400_BAD_REQUEST
    blank_resp = alice_client.post(
        "/accounts/organization/invite/accept/", {"token": "   "}, format="json"
    )
    assert blank_resp.status_code == status.HTTP_400_BAD_REQUEST

    # Tampered token rejected.
    tampered_resp = alice_client.post(
        "/accounts/organization/invite/accept/",
        {"token": f"{token}tampered"},
        format="json",
    )
    assert tampered_resp.status_code == status.HTTP_400_BAD_REQUEST

    # Expired invite rejected.
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        created_at=timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 1)
    )
    expired_resp = alice_client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert expired_resp.status_code == status.HTTP_400_BAD_REQUEST

    # Cancelled invite rejected.
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        created_at=timezone.now(), status=InviteStatus.CANCELLED
    )
    cancelled_resp = alice_client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert cancelled_resp.status_code == status.HTTP_400_BAD_REQUEST


def test_user_without_workspace_access_can_preview_and_accept_invite():
    org, ws = _make_org_with_workspace("no-ws-invite")
    inviter = _make_active_user(org, ws, prefix="owner", level=Level.OWNER)
    existing = User.objects.create_user(
        email=f"active-no-mem-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Active User",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=existing.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=existing,
    )

    tokens = issue_tokens(existing, accept_invites=False)
    client = _bearer_client(tokens["access"])
    token = make_existing_user_invite_token(existing, invite)

    preview = client.get("/accounts/organization/invite/accept/", {"token": token})
    assert preview.status_code == status.HTTP_200_OK, preview.data
    assert preview.data["valid"] is True
    assert preview.data["organization_id"] == str(org.pk)

    resp = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert OrganizationMembership.no_workspace_objects.filter(
        user=existing, organization=org, is_active=True, level=Level.MEMBER
    ).exists()
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=existing, workspace=ws, is_active=True, level=Level.WORKSPACE_MEMBER
    ).exists()


def test_workspace_viewer_in_home_org_can_accept_invite_to_second_org():
    org_a, ws_a = _make_org_with_workspace("viewer-home")
    org_b, ws_b = _make_org_with_workspace("viewer-second")
    viewer = _make_active_user(org_a, ws_a, prefix="viewer", level=Level.VIEWER)
    WorkspaceMembership.no_workspace_objects.filter(user=viewer, workspace=ws_a).update(
        role="workspace_viewer", level=Level.WORKSPACE_VIEWER
    )
    inviter = _make_active_user(org_b, ws_b, prefix="owner-b", level=Level.OWNER)

    invite = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=viewer.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws_b.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=viewer,
    )
    token = make_existing_user_invite_token(viewer, invite)
    tokens = issue_tokens(viewer, accept_invites=False)
    client = _bearer_client(tokens["access"])

    resp = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert OrganizationMembership.no_workspace_objects.filter(
        user=viewer, organization=org_b, is_active=True, level=Level.MEMBER
    ).exists()


@pytest.mark.parametrize("key_type", ["user", "mcp", "system"])
def test_api_key_previews_an_invite_and_the_signed_in_user_accepts_it(key_type):
    org_a, ws_a = _make_org_with_workspace("key-home")
    org_b, ws_b = _make_org_with_workspace("key-second")
    # The only user of org_a, so its system key acts as alice too.
    alice = _make_active_user(org_a, ws_a, prefix="key-alice")
    inviter = _make_active_user(org_b, ws_b, prefix="key-owner", level=Level.OWNER)
    invite = OrganizationInvite.objects.create(
        organization=org_b,
        target_email=alice.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws_b.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter,
        accepted_by=alice,
    )
    token = make_existing_user_invite_token(alice, invite)
    key = OrgApiKey.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a,
        type=key_type,
        user=None if key_type == "system" else alice,
    )
    key_client = APIClient()
    key_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    # Every row counts here, an inactive or soft-deleted one included.
    org_rows = OrganizationMembership._base_manager.filter(
        user=alice, organization=org_b
    )
    workspace_rows = WorkspaceMembership._base_manager.filter(
        user=alice, workspace=ws_b
    )

    preview = key_client.get("/accounts/organization/invite/accept/", {"token": token})
    assert preview.status_code == status.HTTP_200_OK, preview.content
    assert preview.data["email"] == alice.email

    refused = key_client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert refused.data["code"] == "api_key_session"
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not org_rows.exists()
    assert not workspace_rows.exists()
    assert not alice.invited_organizations.filter(pk=org_b.pk).exists()

    # The same token works from alice's own sign-in.
    tokens = issue_tokens(alice, accept_invites=False)
    accepted = _bearer_client(tokens["access"]).post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert accepted.status_code == status.HTTP_200_OK, accepted.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert org_rows.filter(is_active=True, level=Level.MEMBER).exists()
    assert workspace_rows.filter(is_active=True, level=Level.WORKSPACE_MEMBER).exists()
