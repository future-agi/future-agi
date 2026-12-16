"""Regression tests for disabled system keys, expiry renewal races, and workspace re-invite rank checks."""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import APIKeyAuthentication
from accounts.models import OrgApiKey
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


@pytest.mark.django_db
def test_get_keys_returns_403_for_disabled_system_key_without_recreating(
    auth_client, user
):
    """Revoking an organization's system key must not cause GET /accounts/keys/ to 500."""
    org = user.organization
    OrgApiKey.no_workspace_objects.filter(
        organization=org, type="system", deleted=False
    ).delete()
    system_key = OrgApiKey.no_workspace_objects.create(
        organization=org, type="system", enabled=False
    )

    for _ in range(2):
        resp = auth_client.get("/accounts/keys/")
        assert resp.status_code == 403
        body = str(resp.data)
        assert system_key.api_key not in body
        assert system_key.secret_key not in body

    remaining = list(
        OrgApiKey.no_workspace_objects.filter(
            organization=org, type="system", deleted=False
        )
    )
    assert len(remaining) == 1
    assert remaining[0].pk == system_key.pk
    assert remaining[0].enabled is False


@pytest.mark.django_db
def test_expired_key_check_preserves_concurrent_renewal(user):
    """A stale expired-key snapshot must not disable a key renewed concurrently."""
    past = timezone.now() - timedelta(minutes=5)
    future = timezone.now() + timedelta(days=30)
    key = OrgApiKey.no_workspace_objects.create(
        organization=user.organization,
        type="user",
        name="renewed-key",
        enabled=True,
        expires_at=past,
    )
    stale_snapshot = OrgApiKey.no_workspace_objects.get(pk=key.pk)

    # Admin renews the key before the in-flight request runs _reject_if_expired.
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(
        enabled=True, expires_at=future
    )

    auth = APIKeyAuthentication()
    with pytest.raises(AuthenticationFailed):
        auth._reject_if_expired(stale_snapshot)

    refreshed = OrgApiKey.no_workspace_objects.get(pk=key.pk)
    assert refreshed.enabled is True
    assert refreshed.expires_at == future


@pytest.mark.django_db
def test_expired_key_check_disables_unchanged_expired_key(user):
    """An unchanged expired key is still disabled when _reject_if_expired runs."""
    past = timezone.now() - timedelta(minutes=5)
    key = OrgApiKey.no_workspace_objects.create(
        organization=user.organization,
        type="user",
        name="expired-key",
        enabled=True,
        expires_at=past,
    )

    auth = APIKeyAuthentication()
    with pytest.raises(AuthenticationFailed):
        auth._reject_if_expired(key)

    refreshed = OrgApiKey.no_workspace_objects.get(pk=key.pk)
    assert refreshed.enabled is False


def test_reinvite_level_sync_and_peer_rank_guard():
    """Verify WorkspaceMembership level_or_legacy comparisons used by re-invite guard."""
    peer_admin = MagicMock(spec=WorkspaceMembership)
    peer_admin.level_or_legacy = Level.from_string(OrganizationRoles.WORKSPACE_ADMIN)

    member = MagicMock(spec=WorkspaceMembership)
    member.level_or_legacy = Level.from_string(OrganizationRoles.WORKSPACE_MEMBER)

    caller_ws_admin_level = Level.from_string(OrganizationRoles.WORKSPACE_ADMIN)
    assert peer_admin.level_or_legacy >= caller_ws_admin_level
    assert member.level_or_legacy < caller_ws_admin_level
