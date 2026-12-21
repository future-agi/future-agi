"""Workspace scoping for guardrail feedback and organization scoping for sync_keys."""

import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.models.guardrail_feedback import AgentccGuardrailFeedback
from agentcc.services import auth_bridge
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

FEEDBACK_URL = "/agentcc/guardrail-feedback/"
SUMMARY_URL = "/agentcc/guardrail-feedback/summary/"


def _make_user_client(org, workspace, role=OrganizationRoles.MEMBER):
    user = User.objects.create_user(
        email=f"gf-ws-{uuid.uuid4().hex[:8]}@example.test",
        password="testpassword123",
        name="Workspace Reviewer",
        organization=org,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=role,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client, user


@pytest.mark.django_db
class TestGuardrailFeedbackWorkspaceScope:
    def test_sibling_workspace_and_second_org_isolation(self, organization, workspace):
        sibling_ws = Workspace.no_workspace_objects.create(
            name="Sibling Workspace",
            organization=organization,
            is_default=False,
        )
        other_org = Organization.objects.create(name="Second Org")
        other_ws, _ = Workspace.no_workspace_objects.get_or_create(
            organization=other_org,
            is_default=True,
            defaults={"name": "Second Org Default"},
        )

        client_a, user_a = _make_user_client(organization, workspace)
        client_b, user_b = _make_user_client(organization, sibling_ws)
        client_other, user_other = _make_user_client(other_org, other_ws)
        try:
            log_a = AgentccRequestLog.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                request_id="req-ws-a",
                model="gpt-4o",
                provider="openai",
            )
            log_b = AgentccRequestLog.no_workspace_objects.create(
                organization=organization,
                workspace=sibling_ws,
                request_id="req-ws-b",
                model="gpt-4o",
                provider="openai",
            )
            log_other = AgentccRequestLog.no_workspace_objects.create(
                organization=other_org,
                workspace=other_ws,
                request_id="req-other-org",
                model="gpt-4o",
                provider="openai",
            )

            fb_a = AgentccGuardrailFeedback.no_workspace_objects.create(
                organization=organization,
                request_log=log_a,
                check_name="pii_detection",
                feedback=AgentccGuardrailFeedback.CORRECT,
                created_by=user_a,
            )
            fb_b = AgentccGuardrailFeedback.no_workspace_objects.create(
                organization=organization,
                request_log=log_b,
                check_name="pii_detection",
                feedback=AgentccGuardrailFeedback.FALSE_POSITIVE,
                created_by=user_a,
            )
            fb_other = AgentccGuardrailFeedback.no_workspace_objects.create(
                organization=other_org,
                request_log=log_other,
                check_name="pii_detection",
                feedback=AgentccGuardrailFeedback.FALSE_NEGATIVE,
                created_by=user_other,
            )

            # List returns only caller's workspace
            list_a = client_a.get(FEEDBACK_URL)
            assert list_a.status_code == status.HTTP_200_OK
            assert [row["id"] for row in list_a.json()["result"]] == [str(fb_a.id)]

            list_b = client_b.get(FEEDBACK_URL)
            assert list_b.status_code == status.HTTP_200_OK
            assert [row["id"] for row in list_b.json()["result"]] == [str(fb_b.id)]

            # Filtered list by sibling request_log_id returns empty
            filtered_a = client_a.get(f"{FEEDBACK_URL}?request_log_id={log_b.id}")
            assert filtered_a.status_code == status.HTTP_200_OK
            assert filtered_a.json()["result"] == []

            # Retrieve / update / delete on sibling workspace or second org -> 404
            for target_id in (fb_b.id, fb_other.id):
                assert (
                    client_a.get(f"{FEEDBACK_URL}{target_id}/").status_code
                    == status.HTTP_404_NOT_FOUND
                )
                assert (
                    client_a.patch(
                        f"{FEEDBACK_URL}{target_id}/",
                        {"feedback": "unsure"},
                        format="json",
                    ).status_code
                    == status.HTTP_404_NOT_FOUND
                )
                assert (
                    client_a.delete(f"{FEEDBACK_URL}{target_id}/").status_code
                    == status.HTTP_404_NOT_FOUND
                )

            fb_b.refresh_from_db()
            assert fb_b.feedback == AgentccGuardrailFeedback.FALSE_POSITIVE
            assert fb_b.deleted is False

            # Summary aggregates only the caller's workspace
            summary_a = client_a.get(SUMMARY_URL)
            assert summary_a.status_code == status.HTTP_200_OK
            rows_a = summary_a.json()["result"]
            assert len(rows_a) == 1
            assert rows_a[0]["check_name"] == "pii_detection"
            assert rows_a[0]["total_feedback"] == 1
            assert rows_a[0]["correct_count"] == 1
            assert rows_a[0]["false_positive_count"] == 0

            summary_b = client_b.get(SUMMARY_URL)
            assert summary_b.status_code == status.HTTP_200_OK
            rows_b = summary_b.json()["result"]
            assert len(rows_b) == 1
            assert rows_b[0]["total_feedback"] == 1
            assert rows_b[0]["false_positive_count"] == 1
            assert rows_b[0]["correct_count"] == 0

            # Create rejects a request log from a sibling workspace or second org
            for forbidden_log in (log_b, log_other):
                resp = client_a.post(
                    FEEDBACK_URL,
                    {
                        "request_log": str(forbidden_log.id),
                        "check_name": "toxicity",
                        "feedback": "correct",
                    },
                    format="json",
                )
                assert resp.status_code == status.HTTP_400_BAD_REQUEST

            assert not AgentccGuardrailFeedback.no_workspace_objects.filter(
                check_name="toxicity"
            ).exists()
            _ = user_b
        finally:
            client_a.stop_workspace_injection()
            client_b.stop_workspace_injection()
            client_other.stop_workspace_injection()


@pytest.mark.django_db
class TestSyncKeysOrganizationLookupScope:
    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_keys_does_not_mutate_or_rehome_second_org_key(
        self, mock_get_client, organization
    ):
        other_org = Organization.objects.create(name="Other Sync Org")
        other_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw_shared_collision_id",
            name="other-org-key",
            organization=other_org,
            workspace=None,
            key_hash="a" * 64,
            key_prefix="sk-agentcc-other",
            status=AgentccAPIKey.ACTIVE,
        )

        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "gw_shared_collision_id",
                    "name": "caller-org-colliding-entry",
                    "key_prefix": "sk-agentcc-other",
                    "status": "revoked",
                    "source": "sync",
                    "metadata": {"org_id": str(organization.id)},
                }
            ]
        }
        mock_get_client.return_value = mock_client

        auth_bridge.sync_keys(org=organization)

        other_key.refresh_from_db()
        assert other_key.organization_id == other_org.id
        assert other_key.status == AgentccAPIKey.ACTIVE
        assert not AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id="gw_shared_collision_id",
            organization=organization,
        ).exists()

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_keys_orphan_cleanup_skips_second_org_orphan(
        self, mock_get_client, organization
    ):
        other_org = Organization.objects.create(name="Other Orphan Org")
        orphan_id = f"gw_other_org_orphan_{uuid.uuid4().hex[:8]}"
        auth_bridge._record_orphan_gateway_key(orphan_id)
        try:
            mock_client = MagicMock()
            mock_client.list_keys.return_value = {
                "data": [
                    {
                        "id": orphan_id,
                        "name": "other-org-orphan",
                        "key_prefix": "sk-agentcc-o",
                        "status": "active",
                        "source": "sync",
                        "metadata": {"org_id": str(other_org.id)},
                    }
                ]
            }
            mock_get_client.return_value = mock_client

            synced = auth_bridge.sync_keys(org=organization)

            assert synced == 0
            mock_client.revoke_key.assert_not_called()
            assert orphan_id in auth_bridge.pending_orphan_gateway_key_ids()
        finally:
            auth_bridge._clear_orphan_gateway_key(orphan_id)
