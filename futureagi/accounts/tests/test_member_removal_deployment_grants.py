"""Tests that member removal and account deletion retire deployment grants
alongside revoked gateway API keys in consistent lock order."""

from __future__ import annotations

import hashlib
import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import close_old_connections, transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.gateway_key_refs import revoke_member_gateway_keys_in_atomic
from accounts.views.workspace_management import _retire_user_gateway_keys_in_atomic
from agentcc.models.api_key import AgentccAPIKey
from agentcc.models.deployment_grant import AgentccDeploymentGrant
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services import deployment_grants


def _make_key(
    organization, workspace, owner, *, name: str, gw_id: str
) -> AgentccAPIKey:
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        user=owner,
        name=name,
        gateway_key_id=gw_id,
        key_prefix=f"gw_{gw_id[:8]}",
        key_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        status=AgentccAPIKey.ACTIVE,
        expires_at=timezone.now() + timedelta(days=7),
    )


def _make_grant(
    organization,
    workspace,
    parent_key: AgentccAPIKey,
    grant_key: AgentccAPIKey,
    *,
    deployment_id: str = "dep-1",
) -> AgentccDeploymentGrant:
    # Only an agent key can be the parent of a grant.
    AgentccEEAgentKey.objects.get_or_create(
        api_key=parent_key,
        defaults={"organization": organization, "workspace": workspace},
    )
    return AgentccDeploymentGrant.objects.create(
        api_key=grant_key,
        parent_key=parent_key,
        organization=organization,
        workspace=workspace,
        deployment_id=deployment_id,
        idempotency_key_sha256=hashlib.sha256(deployment_id.encode()).hexdigest(),
        revision=1,
        spend_cap_micros=1_000_000,
        expires_at=timezone.now() + timedelta(days=3),
    )


@pytest.mark.django_db
def test_member_removal_revokes_parent_and_other_owner_deployment_grants(
    django_capture_on_commit_callbacks,
):
    org = Organization.objects.create(name="Grant Revoke Org")
    ws = Workspace.objects.create(name="Grant WS", organization=org, is_default=True)
    member = User.objects.create_user(
        email="member-grants@example.com",
        password="password123",
        name="Member",
        organization=org,
    )
    other_owner = User.objects.create_user(
        email="other-owner@example.com",
        password="password123",
        name="Other Owner",
        organization=org,
    )

    parent_key = _make_key(org, ws, member, name="Parent Key", gw_id="gw-parent-1")
    own_grant_key = _make_key(org, ws, member, name="Own Grant", gw_id="gw-grant-own")
    other_grant_key = _make_key(
        org, ws, other_owner, name="Other Grant", gw_id="gw-grant-other"
    )
    own_grant = _make_grant(org, ws, parent_key, own_grant_key, deployment_id="dep-own")
    other_grant = _make_grant(
        org, ws, parent_key, other_grant_key, deployment_id="dep-other"
    )

    with (
        patch(
            "agentcc.services.auth_bridge.revoke_gateway_key_best_effort"
        ) as mock_revoke,
        django_capture_on_commit_callbacks(execute=True),
        transaction.atomic(),
    ):
        reported = revoke_member_gateway_keys_in_atomic(org, member.pk)

    reported_ids = {row["id"] for row in reported}
    assert str(parent_key.id) in reported_ids
    assert str(own_grant_key.id) in reported_ids
    assert str(other_grant_key.id) not in reported_ids

    for key in (parent_key, own_grant_key, other_grant_key):
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.REVOKED

    for grant in (own_grant, other_grant):
        grant.refresh_from_db()
        assert grant.revoked_at is not None
        assert grant.revoked_reason == deployment_grants.REASON_PARENT_REVOKED

    revoked_gw_ids = {call.args[0] for call in mock_revoke.call_args_list}
    assert {"gw-parent-1", "gw-grant-own", "gw-grant-other"} <= revoked_gw_ids
    assert not AgentccDeploymentGrant.objects.filter(
        organization=org,
        revoked_at__isnull=True,
        api_key__status=AgentccAPIKey.REVOKED,
    ).exists()


@pytest.mark.django_db
def test_account_deletion_retires_deployment_grants_across_orgs(
    django_capture_on_commit_callbacks,
):
    org = Organization.objects.create(name="Account Delete Grant Org")
    ws = Workspace.objects.create(name="Delete WS", organization=org, is_default=True)
    target = User.objects.create_user(
        email="delete-target@example.com",
        password="password123",
        name="Target",
        organization=org,
    )
    other_owner = User.objects.create_user(
        email="delete-other@example.com",
        password="password123",
        name="Other",
        organization=org,
    )

    parent_key = _make_key(org, ws, target, name="Target Parent", gw_id="gw-del-parent")
    other_grant_key = _make_key(
        org, ws, other_owner, name="Cascaded Grant", gw_id="gw-del-grant"
    )
    grant = _make_grant(
        org, ws, parent_key, other_grant_key, deployment_id="dep-delete"
    )

    with (
        patch(
            "agentcc.services.auth_bridge.revoke_gateway_key_best_effort"
        ) as mock_revoke,
        django_capture_on_commit_callbacks(execute=True),
        transaction.atomic(),
    ):
        _retire_user_gateway_keys_in_atomic(target)

    parent_key.refresh_from_db()
    other_grant_key.refresh_from_db()
    grant.refresh_from_db()
    assert parent_key.status == AgentccAPIKey.REVOKED
    assert other_grant_key.status == AgentccAPIKey.REVOKED
    assert grant.revoked_at is not None
    assert grant.revoked_reason == deployment_grants.REASON_PARENT_REVOKED
    revoked_gw_ids = {call.args[0] for call in mock_revoke.call_args_list}
    assert {"gw-del-parent", "gw-del-grant"} <= revoked_gw_ids


@pytest.mark.django_db(transaction=True)
def test_concurrent_member_removal_and_grant_key_revoke_do_not_deadlock():
    org = Organization.objects.create(name="Concurrent Lock Order Org")
    ws = Workspace.objects.create(
        name="Concurrent WS", organization=org, is_default=True
    )
    member = User.objects.create_user(
        email="concurrent-member@example.com",
        password="password123",
        name="Concurrent Member",
        organization=org,
    )

    parent_key = _make_key(org, ws, member, name="Conc Parent", gw_id="gw-conc-parent")
    grant_key = _make_key(org, ws, member, name="Conc Grant", gw_id="gw-conc-grant")
    grant = _make_grant(org, ws, parent_key, grant_key, deployment_id="dep-conc")

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def run_member_removal():
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            with (
                patch("agentcc.services.auth_bridge.revoke_gateway_key_best_effort"),
                transaction.atomic(),
            ):
                revoke_member_gateway_keys_in_atomic(org, member.pk)
        except BaseException as exc:
            errors.append(exc)
        finally:
            close_old_connections()

    def run_grant_key_revoke():
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            with transaction.atomic():
                deployment_grants.lock_grant_of(grant_key)
                locked = AgentccAPIKey._base_manager.select_for_update().get(
                    pk=grant_key.pk
                )
                locked.status = AgentccAPIKey.REVOKED
                locked.save(update_fields=["status", "updated_at"])
                deployment_grants.key_revoked(locked)
        except BaseException as exc:
            errors.append(exc)
        finally:
            close_old_connections()

    t1 = threading.Thread(target=run_member_removal)
    t2 = threading.Thread(target=run_grant_key_revoke)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not t1.is_alive()
    assert not t2.is_alive()
    assert errors == []

    parent_key.refresh_from_db()
    grant_key.refresh_from_db()
    grant.refresh_from_db()
    assert parent_key.status == AgentccAPIKey.REVOKED
    assert grant_key.status == AgentccAPIKey.REVOKED
    assert grant.revoked_at is not None
