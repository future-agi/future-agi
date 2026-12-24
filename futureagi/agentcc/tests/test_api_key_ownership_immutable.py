"""Save-time ownership immutability tests for ``AgentccAPIKey``."""

from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey
from agentcc.models.api_key_ownership import ApiKeyOwnershipImmutableError
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db


def _make_org_ws_user(prefix: str):
    org = Organization.objects.create(name=f"{prefix}-org-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name=f"{prefix}-ws-{uuid.uuid4().hex[:8]}", organization=org
    )
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.test",
        password="synthetic-password-123!",
        name=f"{prefix} user",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
    )
    return org, ws, user


def _make_key(organization, workspace=None, user=None):
    return AgentccAPIKey.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        gateway_key_id=f"gw-{uuid.uuid4().hex[:12]}",
        key_prefix="fagi_test",
        key_hash="a" * 64,
        name="Initial key",
        owner="initial-owner-label",
    )


class TestAgentccAPIKeyOwnershipImmutability:
    def test_insert_and_non_ownership_updates_succeed(self):
        org, ws, user = _make_org_ws_user("immut-ok")
        key = _make_key(org, workspace=ws, user=user)

        # Full save updating non-ownership fields including display label `owner`.
        key.name = "Renamed key"
        key.owner = "updated-owner-label"
        key.status = AgentccAPIKey.REVOKED
        key.metadata = {"env": "prod"}
        key.last_used_at = timezone.now()
        key.save()

        # Partial save via update_fields on non-ownership fields.
        key.name = "Renamed again"
        key.save(update_fields=["name"])

        key.refresh_from_db()
        assert key.name == "Renamed again"
        assert key.owner == "updated-owner-label"
        assert key.status == AgentccAPIKey.REVOKED
        assert key.organization_id == org.pk
        assert key.workspace_id == ws.pk
        assert key.user_id == user.pk

    def test_mutating_organization_raises_on_full_and_partial_save(self):
        org_a, ws_a, user_a = _make_org_ws_user("immut-org-a")
        org_b, _, _ = _make_org_ws_user("immut-org-b")
        key = _make_key(org_a, workspace=ws_a, user=user_a)

        key.organization = org_b
        with pytest.raises(ApiKeyOwnershipImmutableError, match="organization"):
            key.save()

        with pytest.raises(ApiKeyOwnershipImmutableError, match="organization"):
            key.save(update_fields=["organization"])

        with pytest.raises(ApiKeyOwnershipImmutableError, match="organization"):
            key.save(update_fields=["organization_id"])

        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert stored.organization_id == org_a.pk

    def test_mutating_workspace_raises_on_reassignment_and_clearing(self):
        org, ws_a, user = _make_org_ws_user("immut-ws")
        ws_b = Workspace.objects.create(
            name=f"immut-ws-b-{uuid.uuid4().hex[:8]}", organization=org
        )
        key = _make_key(org, workspace=ws_a, user=user)

        key.workspace = ws_b
        with pytest.raises(ApiKeyOwnershipImmutableError, match="workspace"):
            key.save()

        key.workspace = None
        with pytest.raises(ApiKeyOwnershipImmutableError, match="workspace"):
            key.save(update_fields=["workspace"])

        stored = AgentccAPIKey._base_manager.get(pk=key.pk)
        assert stored.workspace_id == ws_a.pk

    def test_mutating_user_raises_from_none_between_users_and_to_none(self):
        org, ws, user_a = _make_org_ws_user("immut-user-a")
        _, _, user_b = _make_org_ws_user("immut-user-b")

        unassigned = _make_key(org, workspace=ws, user=None)
        unassigned.user = user_a
        with pytest.raises(ApiKeyOwnershipImmutableError, match="user"):
            unassigned.save()
        with pytest.raises(ApiKeyOwnershipImmutableError, match="user"):
            unassigned.save(update_fields=["user"])

        owned = _make_key(org, workspace=ws, user=user_a)
        owned.user = user_b
        with pytest.raises(ApiKeyOwnershipImmutableError, match="user"):
            owned.save()

        owned.user = None
        with pytest.raises(ApiKeyOwnershipImmutableError, match="user"):
            owned.save(update_fields=["user_id"])

        assert AgentccAPIKey._base_manager.get(pk=unassigned.pk).user_id is None
        assert AgentccAPIKey._base_manager.get(pk=owned.pk).user_id == user_a.pk

    def test_deferred_ownership_fields_allow_saving_non_ownership_changes(self):
        org, ws, user = _make_org_ws_user("immut-defer")
        key = _make_key(org, workspace=ws, user=user)

        slim = AgentccAPIKey._base_manager.only("id", "name").get(pk=key.pk)
        slim.name = "Updated via deferred"
        slim.save(update_fields=["name"])

        assert AgentccAPIKey._base_manager.get(pk=key.pk).name == "Updated via deferred"

    def test_create_with_null_workspace_binds_context_on_insert_and_stays_immutable(
        self,
    ):
        org, ws_a, user = _make_org_ws_user("immut-ctx-insert")
        ws_b = Workspace.objects.create(
            name=f"immut-ctx-b-{uuid.uuid4().hex[:8]}", organization=org
        )
        try:
            set_workspace_context(workspace=ws_a)
            key = _make_key(org, workspace=None, user=user)
            key.refresh_from_db()
            assert key.workspace_id == ws_a.pk

            key.workspace = ws_b
            with pytest.raises(ApiKeyOwnershipImmutableError, match="workspace"):
                key.save()

            key.workspace = None
            with pytest.raises(ApiKeyOwnershipImmutableError, match="workspace"):
                key.save(update_fields=["workspace"])

            assert AgentccAPIKey._base_manager.get(pk=key.pk).workspace_id == ws_a.pk
        finally:
            clear_workspace_context()

    def test_updating_null_workspace_key_under_active_context_never_reassigns_workspace(
        self,
    ):
        org, ws_a, user = _make_org_ws_user("immut-ctx-update")
        try:
            clear_workspace_context()
            key = _make_key(org, workspace=None, user=user)
            assert key.workspace_id is None

            set_workspace_context(workspace=ws_a)
            key.name = "Updated org-wide key"
            key.save()

            stored = AgentccAPIKey._base_manager.get(pk=key.pk)
            assert stored.name == "Updated org-wide key"
            assert stored.workspace_id is None
        finally:
            clear_workspace_context()

    def test_create_with_mismatched_org_workspace_context_does_not_cross_assign(self):
        _, ws_a, _ = _make_org_ws_user("immut-xorg-a")
        org_b, _, user_b = _make_org_ws_user("immut-xorg-b")
        try:
            set_workspace_context(workspace=ws_a)
            key = _make_key(org_b, workspace=None, user=user_b)
            key.refresh_from_db()
            assert key.organization_id == org_b.pk
            assert key.workspace_id is None
        finally:
            clear_workspace_context()
