"""User deactivation and org membership removal publish collector key revocations."""

from __future__ import annotations

import hashlib
import uuid

import pytest
import redis as redis_lib
from django.conf import settings
from django.db import transaction
from rest_framework import status

from accounts.key_cache import FI_AUTH_REVOKE_CHANNEL
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _hash_pair(api_key: str, secret_key: str) -> str:
    return hashlib.sha256(f"{api_key}:{secret_key}".encode()).hexdigest()


def _drain_channel(pubsub) -> list[str]:
    # The channel is server-wide: messages for other tests' keys may arrive
    # too, so callers check for their own key's hash, never an empty list.
    received: list[str] = []
    for _ in range(200):
        msg = pubsub.get_message(timeout=0.15)
        if msg is None:
            break
        if msg.get("type") == "message":
            received.append(msg["data"])
    return received


def test_deactivate_user_api_publishes_key_revocation_to_redis(
    auth_client, organization, workspace
):
    target = User.objects.create_user(
        email=f"deact-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Target User",
        organization=organization,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=target,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=target,
        workspace=workspace,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    target_key = OrgApiKey.objects.create(
        name="target-key",
        organization=organization,
        workspace=workspace,
        user=target,
        type="user",
        enabled=True,
    )

    client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = client.pubsub()
    pubsub.subscribe(FI_AUTH_REVOKE_CHANNEL)
    pubsub.get_message(timeout=2.0)

    try:
        resp = auth_client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(target.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data

        received = _drain_channel(pubsub)
        expected = _hash_pair(target_key.api_key, target_key.secret_key)
        assert expected in received
    finally:
        pubsub.close()
        client.close()


def test_multi_org_deactivation_revokes_only_target_org_keys(
    auth_client, organization, workspace, user
):
    other_org = Organization.objects.create(name=f"OtherOrg-{uuid.uuid4().hex[:8]}")
    other_ws = Workspace.objects.create(
        name="Default",
        organization=other_org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    target = User.objects.create_user(
        email=f"multiorg-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Multi Org User",
        organization=organization,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=target,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=target,
        organization=other_org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=target,
        workspace=workspace,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    key_org_a = OrgApiKey.objects.create(
        name="key-a",
        organization=organization,
        workspace=workspace,
        user=target,
        type="user",
        enabled=True,
    )
    key_org_b = OrgApiKey.objects.create(
        name="key-b",
        organization=other_org,
        workspace=other_ws,
        user=target,
        type="user",
        enabled=True,
    )

    client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = client.pubsub()
    pubsub.subscribe(FI_AUTH_REVOKE_CHANNEL)
    pubsub.get_message(timeout=2.0)

    try:
        resp = auth_client.post(
            "/accounts/user/deactivate/",
            {"user_id": str(target.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data

        received = _drain_channel(pubsub)
        assert _hash_pair(key_org_a.api_key, key_org_a.secret_key) in received
        assert _hash_pair(key_org_b.api_key, key_org_b.secret_key) not in received
    finally:
        pubsub.close()
        client.close()


def test_user_deactivate_account_publishes_after_commit_and_not_on_rollback(
    organization, workspace
):
    target = User.objects.create_user(
        email=f"rollback-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Rollback User",
        organization=organization,
        is_active=True,
    )
    target_key = OrgApiKey.objects.create(
        name="rollback-key",
        organization=organization,
        workspace=workspace,
        user=target,
        type="user",
        enabled=True,
    )
    expected = _hash_pair(target_key.api_key, target_key.secret_key)

    client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = client.pubsub()
    pubsub.subscribe(FI_AUTH_REVOKE_CHANNEL)
    pubsub.get_message(timeout=2.0)

    try:
        try:
            with transaction.atomic():
                target.deactivate_account(organization.id)
                assert expected not in _drain_channel(pubsub)
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        assert expected not in _drain_channel(pubsub)

        target.refresh_from_db()
        assert target.is_active is True
        target.deactivate_account(organization.id)
        assert expected in _drain_channel(pubsub)
    finally:
        pubsub.close()
        client.close()


def test_hard_deleted_user_keys_revoked_after_commit_and_not_on_rollback(
    organization, workspace
):
    """Removing a member hard-deletes the account and its keys cascade away;
    the revocation must still reach collectors once the delete commits."""
    target = User.objects.create_user(
        email=f"hard-delete-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Removed User",
        organization=organization,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=target,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=target,
        workspace=workspace,
        role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    target_key = OrgApiKey.objects.create(
        name="removed-key",
        organization=organization,
        workspace=workspace,
        user=target,
        type="user",
        enabled=True,
    )
    expected = _hash_pair(target_key.api_key, target_key.secret_key)

    client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = client.pubsub()
    pubsub.subscribe(FI_AUTH_REVOKE_CHANNEL)
    pubsub.get_message(timeout=2.0)

    try:
        try:
            with transaction.atomic():
                User.objects.get(pk=target.pk).delete()
                assert expected not in _drain_channel(pubsub)
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        assert expected not in _drain_channel(pubsub)
        assert OrgApiKey.no_workspace_objects.filter(pk=target_key.pk).exists()

        with transaction.atomic():
            User.objects.get(pk=target.pk).delete()
        assert not OrgApiKey.no_workspace_objects.filter(pk=target_key.pk).exists()
        assert expected in _drain_channel(pubsub)
    finally:
        pubsub.close()
        client.close()


def test_unscoped_socket_revalidation_of_active_account_revokes_no_keys(
    organization, workspace
):
    """An unscoped socket notification for an account that stays active (as
    logout or a password reset sends) leaves its keys cached; one sent after
    the account is turned off revokes them."""
    from sockets.membership import close_sockets_for_membership

    target = User.objects.create_user(
        email=f"revalidate-{uuid.uuid4().hex[:8]}@example.com",
        password="StrongPassword123!",
        name="Revalidated User",
        organization=organization,
        is_active=True,
    )
    target_key = OrgApiKey.objects.create(
        name="revalidated-key",
        organization=organization,
        workspace=workspace,
        user=target,
        type="user",
        enabled=True,
    )
    expected = _hash_pair(target_key.api_key, target_key.secret_key)

    client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = client.pubsub()
    pubsub.subscribe(FI_AUTH_REVOKE_CHANNEL)
    pubsub.get_message(timeout=2.0)

    try:
        close_sockets_for_membership(target.pk)
        assert expected not in _drain_channel(pubsub)

        User.objects.filter(pk=target.pk).update(is_active=False)
        close_sockets_for_membership(target.pk)
        assert expected in _drain_channel(pubsub)
    finally:
        pubsub.close()
        client.close()
