"""Verify invite and member-resend emails send a set-password link without a password."""

from unittest.mock import patch

import pytest
from django.core import mail
from django.template.loader import render_to_string
from django.test import override_settings
from rest_framework import status

from accounts.invite_tokens import invite_token_generator
from accounts.models import User
from tfc.constants.levels import Level

LOCMEM_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


@pytest.mark.unit
def test_member_invite_template_renders_set_password_link_without_password():
    html = render_to_string(
        "member_invite.html",
        {
            "org_name": "Acme Org",
            "workspace_name": "Core",
            "invited_by": "Ada Lovelace",
            "email": "grace@example.com",
            "uid": "UID123",
            "token": "TOKEN456",
            "base_url": "https://app.example.test",
            "password": "SHOULD-NEVER-RENDER-999!",
        },
    )
    assert "/auth/jwt/invitation/set-password/UID123/TOKEN456" in html
    assert "SHOULD-NEVER-RENDER-999!" not in html
    assert "Temporary password" not in html
    assert "Rotate this password" not in html


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND=LOCMEM_BACKEND)
def test_workspace_invite_sets_unusable_password_and_sends_link_only(
    auth_client, workspace
):
    mail.outbox = []

    with patch("accounts.views.workspace_management.email_helper") as mock_email:
        resp = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "workspace_ids": [str(workspace.id)],
                "emails": ["invitee_ws@example.com"],
                "role": "Member",
            },
            format="json",
        )

    assert resp.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), resp.data
    invited = User.objects.get(email="invitee_ws@example.com")
    assert not invited.has_usable_password()
    assert mock_email.call_count == 1
    _subject, template, context, recipients = mock_email.call_args.args
    assert template == "member_invite.html"
    assert recipients == ["invitee_ws@example.com"]
    assert "password" not in context
    assert context["uid"]
    assert context["token"]


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND=LOCMEM_BACKEND)
def test_resend_invite_keeps_unusable_password_rotates_token_and_omits_password(
    auth_client, workspace
):
    with patch("accounts.views.workspace_management.email_helper"):
        create_resp = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "workspace_ids": [str(workspace.id)],
                "emails": ["resend_target@example.com"],
                "role": "Member",
            },
            format="json",
        )
    assert create_resp.status_code in (
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    ), create_resp.data

    invited = User.objects.get(email="resend_target@example.com")
    old_password_hash = invited.password
    old_token = invite_token_generator.make_token(invited)

    with patch("accounts.views.workspace_management.email_helper") as mock_email:
        resp = auth_client.post(
            "/accounts/user/resend-invite/",
            {"user_id": str(invited.id)},
            format="json",
        )

    assert resp.status_code == status.HTTP_200_OK, resp.data
    invited.refresh_from_db()
    assert not invited.has_usable_password()
    assert invited.password != old_password_hash
    assert not invite_token_generator.check_token(invited, old_token)
    assert mock_email.call_count == 1
    _subject, template, context, recipients = mock_email.call_args.args
    assert template == "member_invite.html"
    assert recipients == ["resend_target@example.com"]
    assert "password" not in context
    assert invite_token_generator.check_token(invited, context["token"])


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND=LOCMEM_BACKEND)
def test_rbac_organization_invite_creates_unusable_password_account(
    auth_client, workspace
):
    resp = auth_client.post(
        "/accounts/organization/invite/",
        {
            "emails": ["rbac_invitee@example.com"],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
        },
        format="json",
    )

    assert resp.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), resp.data
    invited = User.objects.get(email="rbac_invitee@example.com")
    assert not invited.has_usable_password()
