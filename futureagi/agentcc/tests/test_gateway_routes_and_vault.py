"""PG16 + Redis integration tests for Agentcc decision-models tenancy and managed upstream key vault:
1. GET /agentcc/decisions/models/ (real-DB cross-org tenancy isolation)
2. AgentccManagedUpstreamKey vault CRUD, encryption, masking, active_managed_vault_slots(), and admin masking
"""

import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rest_framework.test import APIRequestFactory, force_authenticate
from structlog.testing import capture_logs

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.admin import AgentccManagedUpstreamKeyAdmin, _ManagedVendorKeyAdminForm
from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey
from agentcc.services import managed_connector_catalog as catalog
from agentcc.services import managed_upstream_keys as vault_keys
from agentcc.services.credential_manager import ENCRYPTED_PREFIX, decrypt_token
from agentcc.views.decision_models import DecisionModelsView
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

DECISION_MODELS_URL = "/agentcc/decisions/models/"
TEST_SECRET_1 = "test-upstream-credential-alpha-0001"
TEST_SECRET_2 = "test-upstream-credential-beta-0002"
TEST_SECRET_3 = "test-upstream-credential-gamma-0003"


def _make_org_user_client(
    org, workspace, *, role=OrganizationRoles.MEMBER.value, level=Level.VIEWER
):
    actor = User.objects.create_user(
        email=f"gateway-vault-{uuid.uuid4().hex}@futureagi.com",
        name="Gateway Vault Test User",
        organization=org,
        organization_role=role,
    )
    OrganizationMembership.objects.update_or_create(
        user=actor,
        organization=org,
        defaults={"level": level, "is_active": True},
    )
    WorkspaceMembership.objects.update_or_create(
        user=actor,
        workspace=workspace,
        defaults={"level": level, "is_active": True},
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=actor)
    client.set_workspace(workspace)
    return actor, client


class TestDecisionModelsCrossOrgTenancy:
    def test_cross_org_non_member_is_refused_with_403(self, organization, workspace):
        other_org = Organization.objects.create(name="Decision Other Org")
        other_ws = Workspace.objects.create(
            name="Decision Other WS", organization=other_org
        )
        other_user, _ = _make_org_user_client(
            other_org,
            other_ws,
            role=OrganizationRoles.OWNER.value,
            level=Level.OWNER,
        )

        req = APIRequestFactory().get(
            DECISION_MODELS_URL, {"org_id": str(organization.id)}
        )
        req.organization = organization  # type: ignore[attr-defined]
        req.workspace = workspace  # type: ignore[attr-defined]
        force_authenticate(req, user=other_user)

        with patch(
            "agentcc.services.gateway_client.get_gateway_client"
        ) as mocked_client:
            resp = DecisionModelsView.as_view()(req)

        assert resp.status_code == 403
        mocked_client.assert_not_called()

    def test_authenticated_org_member_only_fetches_own_org_even_when_org_id_spoofed(
        self, organization, workspace
    ):
        _member, client = _make_org_user_client(organization, workspace)
        fake_gateway = MagicMock()
        fake_gateway.get_decision_models.return_value = {
            "object": "list",
            "data": [
                {
                    "id": "openai/gpt-4o-mini",
                    "object": "model",
                    "provider": "openai",
                    "format": "openai",
                }
            ],
        }
        spoofed_org_id = str(uuid.uuid4())
        with patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=fake_gateway,
        ):
            resp = client.get(DECISION_MODELS_URL, {"org_id": spoofed_org_id})

        assert resp.status_code == 200, resp.content
        assert resp["Cache-Control"] == "no-store"
        fake_gateway.get_decision_models.assert_called_once_with(str(organization.id))


class TestManagedUpstreamKeyVault:
    def test_crud_encryption_rotation_revocation_and_masking(self, organization, user):
        with (
            patch.object(vault_keys, "push_active_config", return_value=True),
            capture_logs() as logs,
        ):
            created = vault_keys.set_key(
                organization,
                "managed_vendor:linear",
                TEST_SECRET_1,
                key_hash="kh_linear_1",
                label="Linear Managed Slot",
                actor=user,
                limit_usd=Decimal("25.00"),
            )

        row = AgentccManagedUpstreamKey.objects.get(pk=created.key.pk)
        assert row.encrypted_key.startswith(ENCRYPTED_PREFIX)
        assert TEST_SECRET_1 not in row.encrypted_key
        assert decrypt_token(row.encrypted_key) == TEST_SECRET_1
        assert row.status == AgentccManagedUpstreamKey.Status.ACTIVE
        assert row.limit_usd == Decimal("25.00")

        # Secret must never appear in repr/str/logs
        for text in (repr(row), str(row), str(logs)):
            assert TEST_SECRET_1 not in text
            assert row.encrypted_key not in text

        # active_managed_vault_slots() returns real persisted slot!
        assert "managed_vendor:linear" in catalog.active_managed_vault_slots()

        # Duplicate active key for same (org, provider_id) refused by service + DB constraint
        with pytest.raises(vault_keys.ManagedUpstreamKeyExists):
            vault_keys.set_key(
                organization,
                "managed_vendor:linear",
                TEST_SECRET_2,
                key_hash="kh_linear_dup",
            )

        with pytest.raises(IntegrityError):
            with transaction.atomic():
                AgentccManagedUpstreamKey.objects.create(
                    organization=organization,
                    provider_id="managed_vendor:linear",
                    encrypted_key=row.encrypted_key,
                    key_hash="kh_linear_db_dup",
                    status=AgentccManagedUpstreamKey.Status.ACTIVE,
                )

        # Cross-org isolation: Org B does not see Org A's keys
        other_org = Organization.objects.create(name="Vault Other Org")
        assert vault_keys.keys_for_org(other_org) == []
        assert vault_keys.assemble_for_push(other_org.id) == {}
        assert vault_keys.assemble_for_push(organization.id) == {
            "managed_vendor:linear": {
                "api_key": TEST_SECRET_1,
                "key_hash": "kh_linear_1",
                "label": "Linear Managed Slot",
            }
        }

        # keys_for_org defers encrypted_key
        listed = vault_keys.keys_for_org(organization)
        assert [item.pk for item in listed] == [row.pk]
        assert "encrypted_key" in listed[0].get_deferred_fields()

        # Rotate replaces active key and disables previous
        with patch.object(vault_keys, "push_active_config", return_value=True):
            rotated = vault_keys.rotate(
                organization,
                "managed_vendor:linear",
                TEST_SECRET_2,
                key_hash="kh_linear_2",
                actor=user,
            )

        row.refresh_from_db()
        assert row.status == AgentccManagedUpstreamKey.Status.DISABLED
        assert row.rotated_at is not None
        assert rotated.key.status == AgentccManagedUpstreamKey.Status.ACTIVE
        assert decrypt_token(rotated.key.encrypted_key) == TEST_SECRET_2
        assert "managed_vendor:linear" in catalog.active_managed_vault_slots()

        # Revoke drops active slot
        with patch.object(vault_keys, "push_active_config", return_value=True):
            revoked = vault_keys.revoke(
                organization, "managed_vendor:linear", actor=user
            )

        assert revoked.key.status == AgentccManagedUpstreamKey.Status.REVOKED
        assert vault_keys.active_key(organization, "managed_vendor:linear") is None
        assert "managed_vendor:linear" not in catalog.active_managed_vault_slots()
        assert vault_keys.assemble_for_push(organization.id) == {}

    def test_refuses_unencrypted_save_and_masks_in_admin(self, organization):
        bad = AgentccManagedUpstreamKey(
            organization=organization,
            provider_id="openrouter",
            encrypted_key=TEST_SECRET_3,
            key_hash="kh_bad",
        )
        with pytest.raises(ValidationError) as exc_info:
            bad.save()
        assert TEST_SECRET_3 not in str(exc_info.value)

        form = _ManagedVendorKeyAdminForm(
            data={
                "organization": str(organization.id),
                "provider_id": "managed_vendor:slack",
                "label": "Slack Slot",
                "status": AgentccManagedUpstreamKey.Status.ACTIVE,
                "plaintext_api_key": TEST_SECRET_3,
            }
        )
        assert form.is_valid(), form.errors
        saved = form.save(commit=True)
        assert saved.encrypted_key.startswith(ENCRYPTED_PREFIX)
        assert TEST_SECRET_3 not in saved.encrypted_key
        assert decrypt_token(saved.encrypted_key) == TEST_SECRET_3
        assert len(saved.key_hash) == 16

        model_admin = AgentccManagedUpstreamKeyAdmin(
            AgentccManagedUpstreamKey, AdminSite()
        )
        assert model_admin.masked_key(saved) == "•••••••• (encrypted)"
        assert TEST_SECRET_3 not in model_admin.masked_key(saved)
        assert model_admin.readiness_indicator(saved) == "Ready (Managed)"

        saved.status = AgentccManagedUpstreamKey.Status.REVOKED
        saved.save(update_fields=["status"])
        assert model_admin.readiness_indicator(saved) == "Needs Key"
