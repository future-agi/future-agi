"""Tests for OME-1846: Django /accounts/omega/session-exchange/ route & auth."""

from __future__ import annotations

import base64
import hashlib
import json
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey, User
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.omega_session import AUDIENCE, HostAssertionSigner


def _ephemeral_signer() -> HostAssertionSigner:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return HostAssertionSigner(
        issuer="https://app.futureagi.com", key_id="test-kid-1", private_key=private_key
    )


@pytest.mark.django_db
def test_omega_session_exchange_browser_token_and_api_key_and_invalid_refusal():
    url = reverse("omega_session_exchange")
    org = Organization.objects.create(name="Omega Exchange Org")
    user = User.objects.create(
        email="owner-omega-exchange@example.com",
        name="Omega Owner",
        organization=org,
        is_active=True,
    )
    ws = Workspace.objects.create(
        organization=org, name="Default", created_by=user, is_active=True
    )
    OrganizationMembership.objects.create(
        user=user, organization=org, role="owner", level=15, is_active=True
    )
    WorkspaceMembership.objects.create(
        user=user, workspace=ws, role="admin", level=8, is_active=True
    )

    token_row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        # A fresh interactive sign-in: the exchange refuses a session without one.
        interactive_auth_at=timezone.now(),
    )
    _sk = (
        settings.SECRET_KEY.encode()
        if isinstance(settings.SECRET_KEY, str)
        else settings.SECRET_KEY
    )
    _fkey = base64.urlsafe_b64encode(hashlib.sha256(_sk).digest())
    bearer = (
        Fernet(_fkey)
        .encrypt(
            json.dumps({"id": str(token_row.pk), "user_id": str(user.pk)}).encode()
        )
        .decode()
    )

    api_key = OrgApiKey.objects.create(
        organization=org,
        workspace=ws,
        user=user,
        api_key="fi_test_pub_key_exchange",
        secret_key="fi_test_sec_key_exchange_value",
        name="Test Exchange Key",
        type="user",
    )

    signer = _ephemeral_signer()
    client = APIClient()

    # Product rollout admission is enforced (and tested) in omega_rollout; this
    # test is about the exchange itself, so the test org is not gated here.
    with (
        patch.object(HostAssertionSigner, "from_environment", return_value=signer),
        patch(
            "accounts.views.omega_session.exchange_claims",
            return_value=(None, None),
        ),
    ):
        # 1. Valid browser token exchanges cleanly
        r_browser = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {bearer}",
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert r_browser.status_code == 200, r_browser.data
        assert r_browser.data["accessToken"]
        assert r_browser["Cache-Control"] == "no-store"

        # 2. Valid personal API key exchanges cleanly
        r_key = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_X_API_KEY=api_key.api_key,
            HTTP_X_SECRET_KEY=api_key.secret_key,
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert r_key.status_code == 200, r_key.data
        assert r_key.data["accessToken"]

        # 3. Invalid API key is refused (401/403) and mints nothing
        r_bad = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_X_API_KEY=api_key.api_key,
            HTTP_X_SECRET_KEY="wrong-secret-key",
        )
        assert r_bad.status_code in (401, 403)
        assert "accessToken" not in (r_bad.data or {})

        # 4. Disabled org API key MUST be refused (401) and mint nothing (QA Blocker #3)
        api_key.enabled = False
        api_key.save(update_fields=["enabled"])
        r_disabled = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_X_API_KEY=api_key.api_key,
            HTTP_X_SECRET_KEY=api_key.secret_key,
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert r_disabled.status_code == 401, r_disabled.data
        assert "accessToken" not in (r_disabled.data or {})

        # 5. Soft-deleted/revoked org API key MUST be refused (401)
        api_key.enabled = True
        api_key.deleted = True
        api_key.save(update_fields=["enabled", "deleted"])
        r_deleted = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_X_API_KEY=api_key.api_key,
            HTTP_X_SECRET_KEY=api_key.secret_key,
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert r_deleted.status_code == 401, r_deleted.data
        assert "accessToken" not in (r_deleted.data or {})

        # 6. Expired org API key MUST be refused (401) and disabled
        from datetime import timedelta

        expired_key = OrgApiKey.objects.create(
            organization=org,
            workspace=ws,
            user=user,
            api_key="fi_test_pub_key_expired",
            secret_key="fi_test_sec_key_expired_value",
            name="Expired Key",
            type="user",
            enabled=True,
            expires_at=timezone.now() - timedelta(minutes=5),
        )
        r_expired = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_X_API_KEY=expired_key.api_key,
            HTTP_X_SECRET_KEY=expired_key.secret_key,
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert r_expired.status_code == 401, r_expired.data
        expired_key.refresh_from_db()
        assert expired_key.enabled is False

        # 7. Multi-org user exchanging in secondary org (different from legacy user.organization) -> 200!
        org2 = Organization.objects.create(name="Secondary Omega Org")
        ws2 = Workspace.objects.create(
            organization=org2, name="Secondary WS", created_by=user, is_active=True
        )
        OrganizationMembership.objects.create(
            user=user, organization=org2, role="owner", level=15, is_active=True
        )
        WorkspaceMembership.objects.create(
            user=user, workspace=ws2, role="admin", level=8, is_active=True
        )
        r_multi = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {bearer}",
            HTTP_X_ORGANIZATION_ID=str(org2.pk),
            HTTP_X_WORKSPACE_ID=str(ws2.pk),
        )
        assert r_multi.status_code == 200, r_multi.data
        assert r_multi.data["accessToken"]
