"""Support sessions cannot create, change, validate, or connect integrations."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from integrations.models import (
    ConnectionStatus,
    GitHubInstallRequest,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _support_client(user, workspace) -> SignedInClient:
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response) -> None:
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def _make_connection(user, workspace, *, conn_status=ConnectionStatus.ACTIVE):
    project = Project.no_workspace_objects.create(
        name="Integration Support Test Project",
        organization=user.organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    return IntegrationConnection.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.LANGFUSE,
        display_name="Original Connection",
        host_url="https://langfuse.example.com",
        encrypted_credentials=CredentialManager.encrypt(
            {"public_key": "pk-saved", "secret_key": "sk-saved"}
        ),
        project=project,
        external_project_name="saved-project",
        status=conn_status,
        backfill_completed=True,
    )


class TestIntegrationConnectionSupportSession:
    def test_support_session_still_reads_connections(self, user, workspace):
        conn = _make_connection(user, workspace)
        support = _support_client(user, workspace)

        list_resp = support.get("/integrations/connections/")
        detail_resp = support.get(f"/integrations/connections/{conn.id}/")

        assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_support_session_cannot_create_connection(
        self, mock_get_service, user, workspace
    ):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [{"id": "p1", "name": "ext-proj"}],
            "total_traces": 0,
        }
        mock_get_service.return_value = mock_svc
        body = {
            "platform": "langfuse",
            "host_url": "https://langfuse.example.com",
            "public_key": "pk-new",
            "secret_key": "sk-new",
            "external_project_name": "ext-proj",
            "backfill_option": "new_only",
        }

        refused = _support_client(user, workspace).post(
            "/integrations/connections/", body, format="json"
        )
        _assert_support_refused(refused)
        mock_get_service.assert_not_called()
        assert not IntegrationConnection.no_workspace_objects.filter(
            organization=user.organization, external_project_name="ext-proj"
        ).exists()

        allowed = sign_in(user, workspace=workspace).post(
            "/integrations/connections/", body, format="json"
        )
        assert allowed.status_code == status.HTTP_201_CREATED, allowed.content
        mock_get_service.assert_called_once()
        assert IntegrationConnection.no_workspace_objects.filter(
            organization=user.organization, external_project_name="ext-proj"
        ).exists()

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_support_session_cannot_update_connection(self, user, workspace, method):
        conn = _make_connection(user, workspace)
        path = f"/integrations/connections/{conn.id}/"
        body = {"display_name": "Updated Name"}

        refused = getattr(_support_client(user, workspace), method)(
            path, body, format="json"
        )
        _assert_support_refused(refused)
        conn.refresh_from_db()
        assert conn.display_name == "Original Connection"

        allowed = getattr(sign_in(user, workspace=workspace), method)(
            path, body, format="json"
        )
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        conn.refresh_from_db()
        assert conn.display_name == "Updated Name"

    def test_support_session_cannot_delete_connection(self, user, workspace):
        conn = _make_connection(user, workspace)
        path = f"/integrations/connections/{conn.id}/"

        refused = _support_client(user, workspace).delete(path)
        _assert_support_refused(refused)
        conn.refresh_from_db()
        assert conn.deleted is False

        allowed = sign_in(user, workspace=workspace).delete(path)
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        conn.refresh_from_db()
        assert conn.deleted is True

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_support_session_cannot_validate_credentials(
        self, mock_get_service, user, workspace
    ):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {"valid": True, "projects": []}
        mock_get_service.return_value = mock_svc
        body = {
            "platform": "langfuse",
            "host_url": "https://langfuse.example.com",
            "public_key": "pk-check",
            "secret_key": "sk-check",
        }

        refused = _support_client(user, workspace).post(
            "/integrations/connections/validate/", body, format="json"
        )
        _assert_support_refused(refused)
        mock_get_service.assert_not_called()

        allowed = sign_in(user, workspace=workspace).post(
            "/integrations/connections/validate/", body, format="json"
        )
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        mock_get_service.assert_called_once()

    def test_support_session_cannot_sync_pause_or_resume_connection(
        self, user, workspace
    ):
        conn = _make_connection(user, workspace)
        support = _support_client(user, workspace)
        own = sign_in(user, workspace=workspace)

        with patch(
            "integrations.temporal.activities.dispatch_connection_sync"
        ) as mock_sync:
            _assert_support_refused(
                support.post(
                    f"/integrations/connections/{conn.id}/sync_now/", {}, format="json"
                )
            )
            mock_sync.assert_not_called()

            synced = own.post(
                f"/integrations/connections/{conn.id}/sync_now/", {}, format="json"
            )
            assert synced.status_code == status.HTTP_200_OK, synced.content
            mock_sync.assert_called_once_with(str(conn.id))

        conn.status = ConnectionStatus.ACTIVE
        conn.save(update_fields=["status"])

        _assert_support_refused(
            support.post(
                f"/integrations/connections/{conn.id}/pause/", {}, format="json"
            )
        )
        conn.refresh_from_db()
        assert conn.status == ConnectionStatus.ACTIVE

        paused = own.post(
            f"/integrations/connections/{conn.id}/pause/", {}, format="json"
        )
        assert paused.status_code == status.HTTP_200_OK, paused.content
        conn.refresh_from_db()
        assert conn.status == ConnectionStatus.PAUSED

        _assert_support_refused(
            support.post(
                f"/integrations/connections/{conn.id}/resume/", {}, format="json"
            )
        )
        conn.refresh_from_db()
        assert conn.status == ConnectionStatus.PAUSED

        resumed = own.post(
            f"/integrations/connections/{conn.id}/resume/", {}, format="json"
        )
        assert resumed.status_code == status.HTTP_200_OK, resumed.content
        conn.refresh_from_db()
        assert conn.status == ConnectionStatus.ACTIVE


class TestGitHubInstallSupportSession:
    @patch(
        "integrations.views.github.start_github_install",
        return_value="https://github.com/apps/test/installations/new?state=s",
    )
    def test_support_session_cannot_start_github_install(
        self, mock_start, user, workspace
    ):
        refused = _support_client(user, workspace).post(
            "/integrations/github/install/", {}, format="json"
        )
        _assert_support_refused(refused)
        mock_start.assert_not_called()

        allowed = sign_in(user, workspace=workspace).post(
            "/integrations/github/install/", {}, format="json"
        )
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        mock_start.assert_called_once()

    @patch(
        "integrations.views.github.complete_github_install",
        return_value=SimpleNamespace(outcome="connected"),
    )
    def test_support_session_cannot_complete_github_install(
        self, mock_complete, user, workspace
    ):
        body = {"state": "signed-state"}
        refused = _support_client(user, workspace).post(
            "/integrations/github/install/complete/", body, format="json"
        )
        _assert_support_refused(refused)
        mock_complete.assert_not_called()

        allowed = sign_in(user, workspace=workspace).post(
            "/integrations/github/install/complete/", body, format="json"
        )
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        mock_complete.assert_called_once()

    def test_support_session_cannot_cancel_github_install_request(
        self, user, workspace
    ):
        path = "/integrations/github/install/request/"
        GitHubInstallRequest.objects.create(
            github_user_id=2002,
            organization=workspace.organization,
            requested_by=user,
            workspace=workspace,
            requested_at=timezone.now(),
        )
        pending = GitHubInstallRequest.objects.filter(
            organization=workspace.organization
        )
        support = _support_client(user, workspace)

        _assert_support_refused(support.delete(path))
        assert pending.count() == 1

        read = support.get(path)
        assert read.status_code == status.HTTP_200_OK, read.content
        assert read.json()["result"]["requested"] is True

        allowed = sign_in(user, workspace=workspace).delete(path)
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert not pending.exists()
