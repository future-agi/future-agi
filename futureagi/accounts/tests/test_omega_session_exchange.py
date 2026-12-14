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
from omega_rollout.testing import admit_for_tests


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
    )
    _sk = (
        settings.SECRET_KEY.encode()
        if isinstance(settings.SECRET_KEY, str)
        else settings.SECRET_KEY
    )
    _fkey = base64.b64encode(hashlib.sha256(_sk).digest())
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
    )

    signer = _ephemeral_signer()
    client = APIClient()

    with patch.object(HostAssertionSigner, "from_environment", return_value=signer):
        # 0. A workspace admitted to no hosted product is refused, minting nothing
        r_dark = client.post(
            url,
            {"audience": AUDIENCE},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {bearer}",
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert r_dark.status_code == 404, r_dark.data
        assert r_dark.data["code"] == "product_not_admitted"
        assert "accessToken" not in r_dark.data

        admit_for_tests(org)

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
