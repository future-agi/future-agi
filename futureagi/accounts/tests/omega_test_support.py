"""Shared helpers for the Omega credential endpoint tests."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric import rsa
from django.utils import timezone

from accounts import omega_admission
from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import WorkspaceMembership
from accounts.omega_session import ASSERTION_PREFIX, HostAssertionSigner

PRODUCTS = {"console": "active"}
EPOCH = 7


def ephemeral_signer():
    # Generated per test run: no key material is stored with the tests.
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return HostAssertionSigner(
        issuer="https://omega-issuer.example.test",
        key_id="test-kid-1",
        private_key=private_key,
    )


def claims_of(access_token):
    assert access_token.startswith(ASSERTION_PREFIX)
    payload = access_token[len(ASSERTION_PREFIX) :].split(".")[1]
    padded = payload + "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def browser_token(user, *, checked_at="now", auth_origin=None, **extra):
    """An encrypted browser access token for a new ACCESS row of ``user``."""
    if checked_at == "now":
        checked_at = timezone.now() - timedelta(seconds=5)
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        interactive_auth_at=checked_at,
        auth_origin=auth_origin,
        **extra,
    )
    token = generate_encrypted_message({"user_id": str(user.pk), "id": str(row.pk)})
    return token, row


def make_member(organization, workspace, *, org_level, ws_level, role="Member"):
    member = User.objects.create_user(
        email=f"omega-{uuid.uuid4().hex[:10]}@futureagi.com",
        password="omega-test-pass-1",
        name="Omega Member",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={"role": role, "level": org_level, "is_active": True},
    )
    if ws_level is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=member,
            workspace=workspace,
            defaults={
                "role": "workspace_member",
                "level": ws_level,
                "is_active": True,
                "organization_membership": membership,
            },
        )
    return member


def make_key(user, organization, workspace=None, **fields):
    fields.setdefault("type", "user")
    suffix = uuid.uuid4().hex
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        api_key=f"omega-pub-{suffix}",
        secret_key=f"omega-sec-{suffix}",
        name="Omega test key",
        **fields,
    )
    # save() fills an empty workspace from the bound workspace context; set the one asked for.
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=workspace)
    key.refresh_from_db()
    return key


def key_headers(key, secret=None):
    return {
        "HTTP_X_API_KEY": key.api_key,
        "HTTP_X_SECRET_KEY": key.secret_key if secret is None else secret,
    }


class FakeRollout:
    """Stands in for the rollout app's ``enforce``, ``service`` and ``store`` modules."""

    class RolloutUnavailable(Exception):
        pass

    def __init__(self):
        self.calls = []
        self.products = dict(PRODUCTS)
        self.unavailable = False

    def require_platform(self, organization_id, workspace_id, *, route):
        self.calls.append((str(organization_id), str(workspace_id), route))
        return SimpleNamespace(products=dict(self.products), epoch=EPOCH)

    def claim_set(self, organization_id, workspace_id):
        self.calls.append((str(organization_id), str(workspace_id), "claim_set"))
        if self.unavailable:
            raise self.RolloutUnavailable()
        return SimpleNamespace(products=dict(self.products), epoch=EPOCH)

    def module(self, name):
        if name == "enforce":
            return SimpleNamespace(require_platform=self.require_platform)
        if name == "service":
            return SimpleNamespace(claim_set=self.claim_set)
        if name == "store":
            return SimpleNamespace(RolloutUnavailable=self.RolloutUnavailable)
        return None


def install_rollout(monkeypatch):
    """Answer rollout questions from a ``FakeRollout`` for the rest of the test."""
    fake = FakeRollout()
    monkeypatch.setattr(omega_admission, "_rollout_module", fake.module)
    return fake


def remove_rollout(monkeypatch):
    """Behave as a build without the rollout app for the rest of the test."""
    monkeypatch.setattr(omega_admission, "_rollout_module", lambda name: None)
