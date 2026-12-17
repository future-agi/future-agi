"""Tests for explicit invite acceptance by existing active users."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.invite_tokens import make_existing_user_invite_token
from accounts.models.auth_token import SOS_ORIGIN, AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from accounts.utils import send_invite_email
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


def test_existing_user_invite_email_contains_accept_link_and_explicit_accept_joins_org():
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
        prepared.deliver()

    mock_mail.assert_called_once()
    _, template, context, recipients = mock_mail.call_args.args
    assert template == "existing_user_invite.html"
    assert recipients == [alice.email]
    assert "invite_link" in context
    invite_link = context["invite_link"]
    assert "/auth/jwt/invitation/accept-existing/" in invite_link
    token = invite_link.rsplit("/auth/jwt/invitation/accept-existing/", 1)[1]

    # Sign-in via issue_tokens (default accept_invites=False) must NOT auto-accept.
    tokens = issue_tokens(alice)
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=alice, organization=org_b, is_active=True
    ).exists()

    # Org-list read must NOT auto-accept pending invites either.
    client = _bearer_client(tokens["access"])
    org_list_before = client.get("/accounts/organizations/")
    assert org_list_before.status_code == status.HTTP_200_OK
    org_ids_before = {
        entry["id"] for entry in org_list_before.data["result"]["organizations"]
    }
    assert str(org_a.pk) in org_ids_before
    assert str(org_b.pk) not in org_ids_before

    # Preview via GET validates the token (even after sign-in updated last_login)
    # without consuming the invite.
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

    # Tampered token rejected.
    alice_tokens = issue_tokens(alice)
    alice_client = _bearer_client(alice_tokens["access"])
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


def test_ai_tool_invite_leaves_active_user_pending_until_accepted():
    from ai_tools.base import ToolContext
    from ai_tools.tests.conftest import run_tool

    org, ws = _make_org_with_workspace("ai-invite")
    inviter = _make_active_user(org, ws, prefix="owner", level=Level.OWNER)
    existing = User.objects.create_user(
        email=f"active-no-mem-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Active User",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )

    ctx = ToolContext(
        user=inviter,
        organization=org,
        workspace=ws,
        support_session=False,
    )
    with patch("accounts.utils.send_invite_email") as mock_send:
        result = run_tool(
            "invite_users",
            {"emails": [existing.email], "role": "Member"},
            ctx,
        )

    assert not result.is_error, result.content
    assert result.data["errors"] == []
    assert [row["status"] for row in result.data["results"]] == ["pending"]

    invite = OrganizationInvite.objects.get(
        organization=org, target_email=existing.email.lower()
    )
    assert invite.status == InviteStatus.PENDING
    mock_send.assert_called_once_with(
        existing.email.lower(), org, inviter, offer=invite
    )
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=existing, organization=org, is_active=True
    ).exists()

    # Accepting via the explicit endpoint activates membership.
    tokens = issue_tokens(existing)
    client = _bearer_client(tokens["access"])
    token = make_existing_user_invite_token(existing, invite)
    resp = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert OrganizationMembership.no_workspace_objects.filter(
        user=existing, organization=org, is_active=True, level=Level.MEMBER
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
    tokens = issue_tokens(viewer)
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
