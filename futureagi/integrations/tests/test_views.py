"""API integration tests for IntegrationConnection and SyncLog viewsets."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from rest_framework import status as http_status
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
    SyncLog,
    SyncStatus,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.project import Project


def _result(response):
    """Extract 'result' from GeneralMethods wrapper."""
    data = response.json()
    return data.get("result", data)


def _posthog_accepted():
    """What ``outbound.request`` returns for a 200 from PostHog."""
    response = requests.Response()
    response.status_code = 200
    response._content = b"{}"
    return response


class _FakeTemporal:
    """Stand-in for ``start_activity`` that applies Temporal's workflow-id rules.

    Starting a workflow whose id is still running raises
    ``WorkflowAlreadyStartedError`` (the FAIL conflict policy, also Temporal's
    default) unless the caller asked for USE_EXISTING. Starts without a
    ``task_id`` get a random id, exactly like the drop-in runner. Nothing ever
    completes, so every started workflow stays "running" for the test.
    """

    def __init__(self, on_first_start=None):
        self.running = set()
        self.started = []
        self._on_first_start = on_first_start

    def __call__(
        self,
        activity_name,
        args=(),
        kwargs=None,
        queue="default",
        task_id=None,
        id_conflict_policy=None,
        **_options,
    ):
        from temporalio.common import WorkflowIDConflictPolicy
        from temporalio.exceptions import WorkflowAlreadyStartedError

        workflow_id = f"task-{task_id or f'{activity_name}-{uuid.uuid4().hex[:8]}'}"
        if workflow_id in self.running:
            if id_conflict_policy == WorkflowIDConflictPolicy.USE_EXISTING:
                return workflow_id
            raise WorkflowAlreadyStartedError(workflow_id, "TaskRunnerWorkflow")
        self.running.add(workflow_id)
        self.started.append(
            {
                "activity_name": activity_name,
                "args": tuple(args),
                "task_id": task_id,
                "id_conflict_policy": id_conflict_policy,
            }
        )
        if self._on_first_start is not None:
            callback, self._on_first_start = self._on_first_start, None
            callback()
        return workflow_id


# ---------------------------------------------------------------------------
# Connection List
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestIntegrationConnectionListAPI:
    URL = "/integrations/connections/"

    def test_unauthenticated(self, api_client):
        resp = api_client.get(self.URL)
        assert resp.status_code in (
            http_status.HTTP_401_UNAUTHORIZED,
            http_status.HTTP_403_FORBIDDEN,
        )

    def test_empty_list(self, auth_client):
        resp = auth_client.get(self.URL)
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["connections"] == []
        assert result["metadata"]["total_count"] == 0

    def test_returns_connections(self, auth_client, integration_connection):
        resp = auth_client.get(self.URL)
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert len(result["connections"]) == 1

    def test_pagination(
        self,
        auth_client,
        organization,
        workspace,
        user,
        int_project,
        encrypted_credentials,
    ):
        # Create 3 connections with unique external_project_name
        for i in range(3):
            IntegrationConnection.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                created_by=user,
                platform="langfuse",
                display_name=f"conn-{i}",
                host_url="https://langfuse.example.com",
                encrypted_credentials=encrypted_credentials,
                project=int_project,
                external_project_name=f"proj-{i}",
                status=ConnectionStatus.ACTIVE,
            )

        resp = auth_client.get(self.URL, {"page_size": 2, "page_number": 0})
        result = _result(resp)
        assert result["metadata"]["total_count"] == 3
        assert result["metadata"]["page_size"] == 2
        assert len(result["connections"]) == 2

    def test_rejects_unknown_query_param(self, auth_client):
        resp = auth_client.get(self.URL, {"legacyPage": 1})
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert resp.json()["details"] == {"legacyPage": ["Unknown field."]}

    def test_excludes_other_org(self, auth_client, integration_connection, db):
        """Connections from other orgs should not be visible."""
        from accounts.models.organization import Organization

        Organization.objects.create(name="Other Org")
        resp = auth_client.get(self.URL)
        result = _result(resp)
        # Only our org's connection
        for conn in result["connections"]:
            assert conn["display_name"] == "Test Langfuse"

    def test_excludes_soft_deleted(self, auth_client, integration_connection):
        integration_connection.deleted = True
        integration_connection.save(update_fields=["deleted"])

        resp = auth_client.get(self.URL)
        result = _result(resp)
        assert result["connections"] == []


# ---------------------------------------------------------------------------
# Connection Retrieve
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestIntegrationConnectionRetrieveAPI:
    def _url(self, pk):
        return f"/integrations/connections/{pk}/"

    def test_retrieve_success(self, auth_client, integration_connection):
        resp = auth_client.get(self._url(integration_connection.id))
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["display_name"] == "Test Langfuse"

    def test_masked_credentials(self, auth_client, integration_connection):
        resp = auth_client.get(self._url(integration_connection.id))
        result = _result(resp)
        assert "****" in result["public_key_display"]
        assert "****" in result["secret_key_display"]

    def test_includes_project_name(self, auth_client, integration_connection):
        resp = auth_client.get(self._url(integration_connection.id))
        result = _result(resp)
        assert result["project_name"] == "Langfuse Import Project"

    def test_not_found(self, auth_client):
        resp = auth_client.get(self._url(uuid.uuid4()))
        assert resp.status_code == http_status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# Connection Create
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestIntegrationConnectionCreateAPI:
    URL = "/integrations/connections/"

    def _payload(self, **overrides):
        data = {
            "platform": "langfuse",
            "host_url": "https://langfuse.example.com",
            "public_key": "pk-lf-test123",
            "secret_key": "sk-lf-test456",
            "external_project_name": "my-lf-project",
            "backfill_option": "new_only",
        }
        data.update(overrides)
        return data

    @patch("integrations.temporal.activities.start_backfill_workflow", new=MagicMock())
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_create_success_new_project(self, mock_get_svc, auth_client):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [{"id": "p1", "name": "my-lf-project"}],
            "total_traces": 100,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload()),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_201_CREATED
        result = _result(resp)
        assert result["platform"] == "langfuse"
        assert result["status"] == "active"
        # Credentials must NOT leak in response
        assert "public_key" not in result
        assert "secret_key" not in result

    @patch("integrations.temporal.activities.start_backfill_workflow", new=MagicMock())
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_create_with_existing_project(self, mock_get_svc, auth_client, int_project):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(project_id=str(int_project.id))),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_201_CREATED

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_create_validates_credentials_first(self, mock_get_svc, auth_client):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": False,
            "error": "Invalid credentials.",
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload()),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    @patch("integrations.temporal.activities.start_backfill_workflow", new=MagicMock())
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_backfill_all_sets_backfilling_status(self, mock_get_svc, auth_client):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(backfill_option="all")),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_201_CREATED
        result = _result(resp)
        assert result["status"] == "backfilling"

    @patch("integrations.temporal.activities.start_backfill_workflow", new=MagicMock())
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_new_only_sets_active_status(self, mock_get_svc, auth_client):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(backfill_option="new_only")),
            content_type="application/json",
        )
        result = _result(resp)
        assert result["status"] == "active"

    @patch("integrations.temporal.activities.start_backfill_workflow", new=MagicMock())
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_duplicate_connection_returns_400(
        self, mock_get_svc, auth_client, integration_connection
    ):
        """IntegrityError on duplicate (org, workspace, platform, external_project_name)."""
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(external_project_name="my-langfuse-project")),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize(
        "backfill",
        [
            {"backfill_option": "all"},
            {
                "backfill_option": "from_date",
                "backfill_from_date": "2026-01-01T00:00:00Z",
            },
        ],
    )
    @patch("integrations.temporal.activities.start_backfill_workflow")
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_backfill_start_failure_marks_connection_error(
        self, mock_get_svc, mock_start_backfill, auth_client, backfill
    ):
        """A backfill that never started must not be left BACKFILLING.

        The row (credentials, project mapping) is kept, but it is moved to
        ERROR with a message the detail page shows, and the backfill stays
        pending so a retry imports the full history.
        """
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc
        mock_start_backfill.side_effect = RuntimeError("Temporal unavailable")

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(**backfill)),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_201_CREATED
        result = _result(resp)
        assert result["status"] == ConnectionStatus.ERROR
        assert result["status_message"]
        connection = IntegrationConnection.no_workspace_objects.get(id=result["id"])
        assert connection.deleted is False
        assert connection.status == ConnectionStatus.ERROR
        assert connection.status_message == result["status_message"]
        assert connection.backfill_completed is False

    @patch("integrations.temporal.activities.start_backfill_workflow")
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_backfill_start_failure_is_retried_by_sync_now(
        self, mock_get_svc, mock_start_backfill, auth_client
    ):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc
        mock_start_backfill.side_effect = RuntimeError("Temporal unavailable")
        created = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(backfill_option="all")),
            content_type="application/json",
        )
        connection_id = _result(created)["id"]

        fake_temporal = _FakeTemporal()
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            resp = auth_client.post(
                f"/integrations/connections/{connection_id}/sync_now/"
            )

        assert resp.status_code == http_status.HTTP_200_OK
        assert [s["args"] for s in fake_temporal.started] == [(connection_id,)]
        connection = IntegrationConnection.no_workspace_objects.get(id=connection_id)
        # SYNCING is a state the worker accepts, so the dispatched run imports
        # the pending backfill instead of returning "not in syncable state".
        assert connection.status == ConnectionStatus.SYNCING
        assert connection.backfill_completed is False

    @patch("integrations.services.posthog_service.outbound.request")
    def test_posthog_without_host_persists_the_validated_host(
        self, mock_request, auth_client
    ):
        """The host PostHog credentials were validated against is the one saved.

        Export reads ``connection.host_url``, so saving anything else sends
        events to a host that was never validated.
        """
        mock_request.return_value = _posthog_accepted()

        resp = auth_client.post(
            self.URL,
            data=json.dumps(
                {
                    "platform": "posthog",
                    "credentials": {"api_key": "phc_test"},
                    "external_project_name": "posthog",
                    "backfill_option": "new_only",
                }
            ),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_201_CREATED
        method, validated_url = mock_request.call_args.args
        assert method == "POST"
        connection = IntegrationConnection.no_workspace_objects.get(
            id=_result(resp)["id"]
        )
        assert connection.host_url == "https://us.i.posthog.com"
        assert validated_url == f"{connection.host_url}/decide/?v=3"

    @patch("integrations.services.posthog_service.outbound.request")
    def test_posthog_placeholder_host_persists_the_validated_host(
        self, mock_request, auth_client
    ):
        """An explicitly submitted placeholder is never saved or returned.

        The placeholder is not a PostHog API host; the saved, returned and
        validated hosts must all be the one events are actually sent to.
        """
        mock_request.return_value = _posthog_accepted()

        resp = auth_client.post(
            self.URL,
            data=json.dumps(
                {
                    "platform": "posthog",
                    "host_url": "https://posthog.com",
                    "credentials": {"api_key": "phc_test"},
                    "external_project_name": "posthog",
                    "backfill_option": "new_only",
                }
            ),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_201_CREATED
        method, validated_url = mock_request.call_args.args
        assert method == "POST"
        assert validated_url == "https://us.i.posthog.com/decide/?v=3"
        connection = IntegrationConnection.no_workspace_objects.get(
            id=_result(resp)["id"]
        )
        assert connection.host_url == "https://us.i.posthog.com"
        assert _result(resp)["host_url"] == connection.host_url
        assert validated_url == f"{connection.host_url}/decide/?v=3"

    @patch("integrations.temporal.activities.start_backfill_workflow")
    @patch("integrations.views.integration_connection.get_integration_service")
    def test_lost_start_ack_does_not_overwrite_a_finished_backfill(
        self, mock_get_svc, mock_start_backfill, auth_client
    ):
        """The start RPC failed on the client side, but Temporal had accepted
        the workflow and a short backfill already finished. The row the worker
        left ACTIVE must not be turned into ERROR.
        """
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        def backfill_finishes_then_ack_is_lost(connection_id):
            IntegrationConnection.no_workspace_objects.filter(id=connection_id).update(
                status=ConnectionStatus.ACTIVE,
                status_message="",
                backfill_completed=True,
                last_synced_at=datetime.now(UTC),
            )
            raise RuntimeError("transport error after the start was accepted")

        mock_start_backfill.side_effect = backfill_finishes_then_ack_is_lost

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(backfill_option="all")),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_201_CREATED
        result = _result(resp)
        assert result["status"] == ConnectionStatus.ACTIVE
        assert result["status_message"] == ""
        connection = IntegrationConnection.no_workspace_objects.get(id=result["id"])
        assert connection.status == ConnectionStatus.ACTIVE
        assert connection.backfill_completed is True

    @patch("integrations.services.posthog_service.outbound.request")
    def test_posthog_custom_host_is_validated_and_saved(
        self, mock_request, auth_client
    ):
        mock_request.return_value = _posthog_accepted()

        resp = auth_client.post(
            self.URL,
            data=json.dumps(
                {
                    "platform": "posthog",
                    "host_url": "https://eu.i.posthog.com/",
                    "credentials": {"api_key": "phc_test"},
                    "external_project_name": "posthog",
                    "backfill_option": "new_only",
                }
            ),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_201_CREATED
        assert mock_request.call_args.args == (
            "POST",
            "https://eu.i.posthog.com/decide/?v=3",
        )
        connection = IntegrationConnection.no_workspace_objects.get(
            id=_result(resp)["id"]
        )
        assert connection.host_url.rstrip("/") == "https://eu.i.posthog.com"

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_create_nonexistent_project_id_returns_400(self, mock_get_svc, auth_client):
        """Providing a project_id that doesn't exist should return 400."""
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(project_id=str(uuid.uuid4()))),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_create_refuses_project_from_another_organization(
        self, mock_get_svc, auth_client
    ):
        """A project_id owned by another organization must be refused."""
        from accounts.models.organization import Organization
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project

        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc
        other_org = Organization.objects.create(name="Other Integration Org")
        other_project = Project.no_workspace_objects.create(
            name="Other Org Project",
            organization=other_org,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload(project_id=str(other_project.id))),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        body = resp.json()
        message = (body.get("result") or body.get("detail") or "").lower()
        assert "project not found" in message
        assert not IntegrationConnection.no_workspace_objects.filter(
            project=other_project
        ).exists()


# ---------------------------------------------------------------------------
# Connection Create: organization and workspace come from the request
# ---------------------------------------------------------------------------


def _mock_valid_service(mock_get_svc):
    mock_svc = MagicMock()
    mock_svc.validate_credentials.return_value = {
        "valid": True,
        "projects": [{"id": "p1", "name": "my-lf-project"}],
        "total_traces": 0,
    }
    mock_get_svc.return_value = mock_svc
    return mock_svc


def _override_request_context(**attrs):
    """Set ``attrs`` on the request after authentication has run.

    The test client always sets ``request.organization`` from the workspace
    header. This models a request whose organization is unset, or whose
    workspace is outside its organization.
    """
    from integrations.views.integration_connection import IntegrationConnectionViewSet

    def _initial(view_self, request, *args, **kwargs):
        APIView.initial(view_self, request, *args, **kwargs)
        for name, value in attrs.items():
            setattr(request, name, value)

    return patch.object(IntegrationConnectionViewSet, "initial", _initial)


def _error_message(response):
    body = response.json()
    return str(body.get("result") or body.get("detail") or "").lower()


@pytest.fixture
def org_b_with_ws(user):
    """A second organization the user belongs to, with its default workspace.

    The user's profile organization stays the first organization.
    """
    org_b = Organization.objects.create(name="Integrations Org B")
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )
    clear_workspace_context()
    set_workspace_context(organization=org_b)
    ws_b = Workspace.objects.create(
        name="Integrations Org B Workspace",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    clear_workspace_context()
    return org_b, ws_b


@pytest.fixture
def org_b_client(user, org_b_with_ws):
    """The same user, acting in org B's workspace."""
    _, ws_b = org_b_with_ws
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws_b)
    yield client
    client.stop_workspace_injection()


@pytest.mark.django_db
@pytest.mark.api
class TestCreateUsesRequestOrganization:
    URL = "/integrations/connections/"

    @staticmethod
    def _langfuse_payload():
        return {
            "platform": "langfuse",
            "host_url": "https://langfuse.example.com",
            "public_key": "pk-lf-test123",
            "secret_key": "sk-lf-test456",
            "external_project_name": "my-lf-project",
            "backfill_option": "new_only",
        }

    @staticmethod
    def _linear_payload():
        return {
            "platform": "linear",
            "host_url": "https://linear.app",
            "credentials": {"api_key": "lin_api_test_abc123"},
            "external_project_name": "Engineering",
            "backfill_option": "new_only",
        }

    def _post(self, client, payload):
        return client.post(
            self.URL,
            data=json.dumps(payload),
            content_type="application/json",
        )

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_single_org_create_saves_under_request_org(
        self, mock_get_svc, auth_client, organization, workspace
    ):
        _mock_valid_service(mock_get_svc)

        resp = self._post(auth_client, self._langfuse_payload())

        assert resp.status_code == http_status.HTTP_201_CREATED
        conn = IntegrationConnection.no_workspace_objects.get(
            external_project_name="my-lf-project"
        )
        assert conn.organization_id == organization.id
        assert conn.workspace_id == workspace.id
        assert conn.project.organization_id == organization.id
        assert conn.project.workspace_id == workspace.id

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_member_of_two_orgs_creates_in_request_org(
        self, mock_get_svc, user, organization, org_b_with_ws, org_b_client
    ):
        _mock_valid_service(mock_get_svc)
        org_b, ws_b = org_b_with_ws
        user.refresh_from_db()
        assert user.organization_id == organization.id

        resp = self._post(org_b_client, self._langfuse_payload())

        assert resp.status_code == http_status.HTTP_201_CREATED
        conn = IntegrationConnection.no_workspace_objects.get(
            external_project_name="my-lf-project"
        )
        assert conn.organization_id == org_b.id
        assert conn.workspace_id == ws_b.id
        assert conn.project.organization_id == org_b.id
        assert conn.project.workspace_id == ws_b.id
        assert not IntegrationConnection.no_workspace_objects.filter(
            organization=organization
        ).exists()

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_action_only_duplicate_check_scoped_to_request_org(
        self, mock_get_svc, organization, workspace, org_b_with_ws, org_b_client
    ):
        _mock_valid_service(mock_get_svc)
        org_b, ws_b = org_b_with_ws
        # A live Linear connection in the profile organization must not block
        # a create in the organization the request is acting in.
        IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            platform="linear",
            display_name="Linear",
            host_url="https://linear.app",
            encrypted_credentials=b"existing",
            external_project_name="Engineering",
            status=ConnectionStatus.ACTIVE,
        )

        first = self._post(org_b_client, self._linear_payload())
        assert first.status_code == http_status.HTTP_201_CREATED

        second = self._post(org_b_client, self._linear_payload())
        assert second.status_code == http_status.HTTP_400_BAD_REQUEST
        assert "edit" in _error_message(second)

        assert (
            IntegrationConnection.no_workspace_objects.filter(
                organization=org_b, workspace=ws_b, platform="linear"
            ).count()
            == 1
        )
        assert (
            IntegrationConnection.no_workspace_objects.filter(
                organization=organization, platform="linear"
            ).count()
            == 1
        )

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_former_member_creates_in_request_org_not_profile_org(
        self, mock_get_svc, user, organization, org_b_with_ws, org_b_client
    ):
        _mock_valid_service(mock_get_svc)
        org_b, ws_b = org_b_with_ws
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)
        user.refresh_from_db()
        assert user.organization_id == organization.id

        resp = self._post(org_b_client, self._langfuse_payload())

        assert resp.status_code == http_status.HTTP_201_CREATED
        assert (
            IntegrationConnection.no_workspace_objects.filter(
                organization=org_b, workspace=ws_b
            ).count()
            == 1
        )
        assert not IntegrationConnection.no_workspace_objects.filter(
            organization=organization
        ).exists()
        assert not Project.no_workspace_objects.filter(
            organization=organization, name="my-lf-project"
        ).exists()

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_former_member_without_request_org_is_refused(
        self, mock_get_svc, user, organization, org_b_with_ws, org_b_client
    ):
        _mock_valid_service(mock_get_svc)
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

        with _override_request_context(organization=None):
            resp = self._post(org_b_client, self._langfuse_payload())

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert "organization" in _error_message(resp)
        mock_get_svc.assert_not_called()
        assert not IntegrationConnection.no_workspace_objects.exists()
        assert not Project.no_workspace_objects.filter(
            organization=organization, name="my-lf-project"
        ).exists()

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_workspace_outside_request_org_is_refused(
        self, mock_get_svc, organization, workspace, org_b_with_ws, org_b_client
    ):
        _mock_valid_service(mock_get_svc)

        # Request organization is org B; workspace is the first org's.
        with _override_request_context(workspace=workspace):
            resp = self._post(org_b_client, self._langfuse_payload())

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        mock_get_svc.assert_not_called()
        assert not IntegrationConnection.no_workspace_objects.exists()

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_request_without_organization_is_refused(
        self, mock_get_svc, auth_client, organization
    ):
        _mock_valid_service(mock_get_svc)

        with _override_request_context(organization=None):
            resp = self._post(auth_client, self._langfuse_payload())

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert "organization" in _error_message(resp)
        mock_get_svc.assert_not_called()
        assert not IntegrationConnection.no_workspace_objects.exists()
        assert not Project.no_workspace_objects.filter(
            organization=organization, name="my-lf-project"
        ).exists()


# ---------------------------------------------------------------------------
# Connection Update
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestIntegrationConnectionUpdateAPI:
    def _url(self, pk):
        return f"/integrations/connections/{pk}/"

    def test_patch_display_name(self, auth_client, integration_connection):
        resp = auth_client.patch(
            self._url(integration_connection.id),
            data=json.dumps({"display_name": "New Name"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["display_name"] == "New Name"

    def test_put_display_name_uses_strict_update_contract(
        self, auth_client, integration_connection
    ):
        resp = auth_client.put(
            self._url(integration_connection.id),
            data=json.dumps({"display_name": "PUT Name"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["display_name"] == "PUT Name"
        assert result["status"] == "active"

    def test_put_rejects_status_mutation(self, auth_client, integration_connection):
        resp = auth_client.put(
            self._url(integration_connection.id),
            data=json.dumps({"display_name": "PUT Name", "status": "paused"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert resp.json()["details"] == {"status": ["Unknown field."]}
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE
        assert integration_connection.display_name == "Test Langfuse"

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_patch_credentials_re_validates(
        self, mock_get_svc, auth_client, integration_connection
    ):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.patch(
            self._url(integration_connection.id),
            data=json.dumps({"public_key": "pk-lf-newkey"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_200_OK
        mock_svc.validate_credentials.assert_called_once()

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_patch_invalid_credentials_400(
        self, mock_get_svc, auth_client, integration_connection
    ):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": False,
            "error": "bad creds",
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.patch(
            self._url(integration_connection.id),
            data=json.dumps({"public_key": "pk-lf-bad"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_patch_credentials_clears_error_status(
        self, mock_get_svc, auth_client, error_connection
    ):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.patch(
            self._url(error_connection.id),
            data=json.dumps({"public_key": "pk-lf-fixed"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["status"] == "active"

    def test_patch_display_name_does_not_clear_error(
        self, auth_client, error_connection
    ):
        """Patching only display_name on an error connection should NOT clear error status."""
        resp = auth_client.patch(
            self._url(error_connection.id),
            data=json.dumps({"display_name": "Renamed"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["status"] == "error"

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_patch_only_secret_key_re_validates(
        self, mock_get_svc, auth_client, integration_connection
    ):
        """Updating only secret_key should re-validate with old public_key."""
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.patch(
            self._url(integration_connection.id),
            data=json.dumps({"secret_key": "sk-lf-newsecret"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_200_OK
        # Verify validate was called with a dict containing the old public_key
        call_kwargs = mock_svc.validate_credentials.call_args
        creds = call_kwargs.kwargs.get("credentials") or call_kwargs[1].get(
            "credentials"
        )
        assert "pk-lf-" in creds["public_key"]


# ---------------------------------------------------------------------------
# Connection Delete
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestIntegrationConnectionDeleteAPI:
    def test_soft_delete(self, auth_client, integration_connection):
        url = f"/integrations/connections/{integration_connection.id}/"
        resp = auth_client.delete(url)
        assert resp.status_code == http_status.HTTP_200_OK

        integration_connection.refresh_from_db()
        assert integration_connection.deleted is True

    def test_delete_other_org_forbidden(self, auth_client, db):
        """Cannot delete a connection that doesn't belong to our org."""
        resp = auth_client.delete(f"/integrations/connections/{uuid.uuid4()}/")
        assert resp.status_code == http_status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# Validate Action
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestValidateAction:
    URL = "/integrations/connections/validate/"

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_validate_success(self, mock_get_svc, auth_client):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [{"id": "p1", "name": "test"}],
            "total_traces": 50,
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(
                {
                    "platform": "langfuse",
                    "host_url": "https://langfuse.example.com",
                    "public_key": "pk-lf-test",
                    "secret_key": "sk-lf-test",
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["valid"] is True

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_validate_invalid_credentials(self, mock_get_svc, auth_client):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": False,
            "error": "Invalid credentials.",
        }
        mock_get_svc.return_value = mock_svc

        resp = auth_client.post(
            self.URL,
            data=json.dumps(
                {
                    "platform": "langfuse",
                    "host_url": "https://langfuse.example.com",
                    "public_key": "pk-lf-bad",
                    "secret_key": "sk-lf-bad",
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_validate_missing_fields(self, auth_client):
        resp = auth_client.post(
            self.URL,
            data=json.dumps({"platform": "langfuse"}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------------------
# Sync Now Action
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestSyncNowAction:
    def _url(self, pk):
        return f"/integrations/connections/{pk}/sync_now/"

    def test_sync_now_dispatches(self, auth_client, integration_connection):
        from temporalio.common import WorkflowIDConflictPolicy

        fake_temporal = _FakeTemporal()
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            resp = auth_client.post(self._url(integration_connection.id))

        assert resp.status_code == http_status.HTTP_200_OK
        connection_id = str(integration_connection.id)
        assert fake_temporal.started == [
            {
                "activity_name": "sync_integration_connection",
                "args": (connection_id,),
                "task_id": f"integration-sync-{connection_id}",
                "id_conflict_policy": WorkflowIDConflictPolicy.FAIL,
            }
        ]
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.SYNCING

    def test_overlapping_sync_now_dispatches_once(
        self, auth_client, integration_connection
    ):
        """A second request arriving while the first is dispatching gets 409.

        The second request is issued from inside the first one's workflow
        start, i.e. after the first passed the status check but before the
        worker has picked anything up.
        """
        url = self._url(integration_connection.id)
        overlapping = {}

        def second_request():
            overlapping["response"] = auth_client.post(url)

        fake_temporal = _FakeTemporal(on_first_start=second_request)
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            first = auth_client.post(url)

        assert first.status_code == http_status.HTTP_200_OK
        assert overlapping["response"].status_code == http_status.HTTP_409_CONFLICT
        assert len(fake_temporal.started) == 1

    def test_sync_now_rejected_while_scheduled_sync_in_flight(
        self, auth_client, integration_connection
    ):
        """Manual and scheduled dispatch share one workflow id per connection.

        The poller has started a sync that the worker has not picked up yet
        (the row is still ACTIVE), so the manual request must be refused and
        must not leave the row claimed as SYNCING.
        """
        from integrations.temporal.activities import poll_active_integrations

        fake_temporal = _FakeTemporal()
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            poll_active_integrations._original_func()
            resp = auth_client.post(self._url(integration_connection.id))

        assert resp.status_code == http_status.HTTP_409_CONFLICT
        connection_id = str(integration_connection.id)
        started = [s for s in fake_temporal.started if s["args"] == (connection_id,)]
        assert len(started) == 1
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE

    def test_sync_now_rejects_body_fields(self, auth_client, integration_connection):
        resp = auth_client.post(
            self._url(integration_connection.id),
            data=json.dumps({"unexpected": True}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert resp.json()["details"]["unexpected"] == ["Unknown field."]

    def test_sync_now_already_syncing(self, auth_client, syncing_connection):
        fake_temporal = _FakeTemporal()
        fake_temporal.running.add(f"task-integration-sync-{syncing_connection.id}")
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            resp = auth_client.post(self._url(syncing_connection.id))
        assert resp.status_code == http_status.HTTP_409_CONFLICT
        assert fake_temporal.started == []
        syncing_connection.refresh_from_db()
        assert syncing_connection.status == ConnectionStatus.SYNCING

    @pytest.mark.parametrize("stuck_status", ["syncing", "backfilling"])
    def test_sync_now_recovers_a_claim_with_no_live_workflow(
        self, auth_client, integration_connection, stuck_status
    ):
        """The row says a sync is under way but its dispatch never ran.

        The API process stopped between the claim and the start, or the
        workflow timed out in the queue. Temporal has nothing running for the
        connection, so Sync Now starts the sync instead of refusing forever.
        """
        IntegrationConnection.no_workspace_objects.filter(
            id=integration_connection.id
        ).update(status=stuck_status)

        fake_temporal = _FakeTemporal()
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            resp = auth_client.post(self._url(integration_connection.id))

        assert resp.status_code == http_status.HTTP_200_OK
        assert [s["task_id"] for s in fake_temporal.started] == [
            f"integration-sync-{integration_connection.id}"
        ]
        integration_connection.refresh_from_db()
        assert integration_connection.status == stuck_status

    def test_conflict_leaves_the_scheduled_workers_status_alone(
        self, auth_client, integration_connection
    ):
        """Sync Now claims the still-ACTIVE row of a queued scheduled sync,
        whose worker then saves SYNCING before the manual start is refused.
        The refusal must not hand the row back to ACTIVE under that worker.
        """
        from temporalio.exceptions import WorkflowAlreadyStartedError

        def worker_takes_the_row_then_start_is_refused(*_args, task_id=None, **_kw):
            row = IntegrationConnection.no_workspace_objects.get(
                id=integration_connection.id
            )
            row.status = ConnectionStatus.SYNCING
            row.save(update_fields=["status", "updated_at"])
            raise WorkflowAlreadyStartedError(f"task-{task_id}", "TaskRunnerWorkflow")

        with patch(
            "tfc.temporal.drop_in.runner.start_activity",
            side_effect=worker_takes_the_row_then_start_is_refused,
        ):
            resp = auth_client.post(self._url(integration_connection.id))

        assert resp.status_code == http_status.HTTP_409_CONFLICT
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.SYNCING

    def test_row_claimed_after_lookup_is_not_claimed_again(
        self, auth_client, integration_connection
    ):
        """The row turns SYNCING between the request's read and its claim.

        The request still holds the ACTIVE row it read, so it passes the
        status checks; the conditional claim then matches nothing, and the
        request must refuse instead of starting a second workflow.
        """
        from integrations.views.integration_connection import (
            IntegrationConnectionViewSet,
        )

        read_row = IntegrationConnectionViewSet.get_object

        def read_then_row_is_claimed(view):
            instance = read_row(view)
            IntegrationConnection.no_workspace_objects.filter(id=instance.id).update(
                status=ConnectionStatus.SYNCING
            )
            return instance

        fake_temporal = _FakeTemporal()
        with (
            patch.object(
                IntegrationConnectionViewSet,
                "get_object",
                new=read_then_row_is_claimed,
            ),
            patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal),
        ):
            resp = auth_client.post(self._url(integration_connection.id))

        assert resp.status_code == http_status.HTTP_409_CONFLICT
        assert fake_temporal.started == []
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.SYNCING

    def test_sync_now_paused(self, auth_client, paused_connection):
        resp = auth_client.post(self._url(paused_connection.id))
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_sync_now_cooldown(
        self, mock_dispatch, auth_client, integration_connection
    ):
        integration_connection.last_synced_at = datetime.now(UTC) - timedelta(
            seconds=10
        )
        integration_connection.save(update_fields=["last_synced_at"])

        resp = auth_client.post(self._url(integration_connection.id))
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert "wait" in _result(resp).lower()
        mock_dispatch.assert_not_called()
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE

    def test_sync_now_backfilling_returns_409(
        self, auth_client, backfilling_connection
    ):
        """BACKFILLING with its workflow still live is rejected with 409."""
        fake_temporal = _FakeTemporal()
        fake_temporal.running.add(f"task-integration-sync-{backfilling_connection.id}")
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            resp = auth_client.post(self._url(backfilling_connection.id))
        assert resp.status_code == http_status.HTTP_409_CONFLICT
        assert fake_temporal.started == []

    @patch("tfc.temporal.drop_in.runner.start_activity")
    def test_sync_now_dispatch_failure_returns_400(
        self, mock_start_activity, auth_client, integration_connection
    ):
        """If dispatch raises, return 400 and release the claim."""
        mock_start_activity.side_effect = RuntimeError("Temporal unavailable")
        resp = auth_client.post(self._url(integration_connection.id))
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        integration_connection.refresh_from_db()
        assert integration_connection.status == ConnectionStatus.ACTIVE

    @patch("integrations.temporal.activities.dispatch_connection_sync")
    def test_sync_now_after_cooldown_succeeds(
        self, mock_dispatch, auth_client, integration_connection
    ):
        """Exactly 60 seconds elapsed should allow sync."""
        integration_connection.last_synced_at = datetime.now(UTC) - timedelta(
            seconds=61
        )
        integration_connection.save(update_fields=["last_synced_at"])

        resp = auth_client.post(self._url(integration_connection.id))
        assert resp.status_code == http_status.HTTP_200_OK
        mock_dispatch.assert_called_once_with(str(integration_connection.id))

    def test_sync_now_error_connection_dispatches(self, auth_client, error_connection):
        """ERROR connections can be manually synced (not blocked).

        The row is claimed as SYNCING before dispatch; the worker skips ERROR
        rows, so dispatching without the claim would be a silent no-op.
        """
        fake_temporal = _FakeTemporal()
        with patch("tfc.temporal.drop_in.runner.start_activity", new=fake_temporal):
            resp = auth_client.post(self._url(error_connection.id))

        assert resp.status_code == http_status.HTTP_200_OK
        assert len(fake_temporal.started) == 1
        error_connection.refresh_from_db()
        assert error_connection.status == ConnectionStatus.SYNCING


# ---------------------------------------------------------------------------
# Pause / Resume Actions
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestPauseResumeActions:
    def test_pause_active(self, auth_client, integration_connection):
        url = f"/integrations/connections/{integration_connection.id}/pause/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["status"] == "paused"

    def test_pause_rejects_body_fields(self, auth_client, integration_connection):
        url = f"/integrations/connections/{integration_connection.id}/pause/"
        resp = auth_client.post(
            url,
            data=json.dumps({"unexpected": True}),
            content_type="application/json",
        )
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert resp.json()["details"]["unexpected"] == ["Unknown field."]

    def test_pause_already_paused(self, auth_client, paused_connection):
        url = f"/integrations/connections/{paused_connection.id}/pause/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_resume_paused(self, auth_client, paused_connection):
        url = f"/integrations/connections/{paused_connection.id}/resume/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["status"] == "active"

    def test_resume_non_paused(self, auth_client, integration_connection):
        url = f"/integrations/connections/{integration_connection.id}/resume/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_resume_no_project(self, auth_client, paused_connection):
        paused_connection.project = None
        paused_connection.save(update_fields=["project"])

        url = f"/integrations/connections/{paused_connection.id}/resume/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_resume_error_connection_rejected(self, auth_client, error_connection):
        """Cannot resume an ERROR connection (only paused can be resumed)."""
        url = f"/integrations/connections/{error_connection.id}/resume/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_pause_and_resume_round_trip(self, auth_client, integration_connection):
        """Pause then resume should return to active."""
        pk = integration_connection.id
        resp1 = auth_client.post(f"/integrations/connections/{pk}/pause/")
        assert _result(resp1)["status"] == "paused"

        resp2 = auth_client.post(f"/integrations/connections/{pk}/resume/")
        assert _result(resp2)["status"] == "active"

    def test_pause_error_connection_succeeds(self, auth_client, error_connection):
        """ERROR connections can be paused (only already-paused is rejected)."""
        url = f"/integrations/connections/{error_connection.id}/pause/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_200_OK
        assert _result(resp)["status"] == "paused"

    def test_resume_syncing_connection_rejected(self, auth_client, syncing_connection):
        """SYNCING connections cannot be resumed (not paused)."""
        url = f"/integrations/connections/{syncing_connection.id}/resume/"
        resp = auth_client.post(url)
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------------------
# Sync Log List
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestSyncLogListAPI:
    URL = "/integrations/sync-logs/"

    def test_list_unauthenticated(self, api_client):
        resp = api_client.get(self.URL)
        assert resp.status_code in (
            http_status.HTTP_401_UNAUTHORIZED,
            http_status.HTTP_403_FORBIDDEN,
        )

    def test_list_sync_logs(self, auth_client, sync_log):
        resp = auth_client.get(self.URL)
        assert resp.status_code == http_status.HTTP_200_OK
        result = _result(resp)
        assert result["metadata"]["total_count"] == 1
        assert len(result["sync_logs"]) == 1

    def test_filter_by_connection(self, auth_client, sync_log, integration_connection):
        resp = auth_client.get(
            self.URL, {"connection_id": str(integration_connection.id)}
        )
        result = _result(resp)
        assert result["metadata"]["total_count"] == 1

    def test_filter_wrong_connection(self, auth_client, sync_log):
        resp = auth_client.get(self.URL, {"connection_id": str(uuid.uuid4())})
        result = _result(resp)
        assert result["metadata"]["total_count"] == 0

    def test_rejects_invalid_connection_id(self, auth_client):
        resp = auth_client.get(self.URL, {"connection_id": "not-a-uuid"})
        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST
        assert resp.json()["details"]["connection_id"] == ["Must be a valid UUID."]

    def test_list_without_request_organization_does_not_use_profile_org(
        self, api_client, user, sync_log
    ):
        """No request organization means no logs, not the user's profile org."""
        api_client.force_authenticate(user=user)

        resp = api_client.get(self.URL)

        assert resp.status_code == http_status.HTTP_200_OK
        assert _result(resp)["metadata"]["total_count"] == 0

    def test_excludes_other_workspace_logs(
        self,
        auth_client,
        organization,
        workspace,
        user,
        encrypted_credentials,
    ):
        """Sync logs must follow the same workspace scope as connections."""
        other_workspace = Workspace.objects.create(
            name="Other Integration Workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        other_connection = IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=other_workspace,
            created_by=user,
            platform=IntegrationPlatform.LANGFUSE,
            display_name="Other Workspace Langfuse",
            host_url="https://langfuse.example.com",
            encrypted_credentials=encrypted_credentials,
            external_project_name="other-workspace-project",
            status=ConnectionStatus.ACTIVE,
            sync_interval_seconds=300,
            backfill_completed=True,
        )
        SyncLog.objects.create(
            connection=other_connection,
            status=SyncStatus.SUCCESS,
            started_at=datetime.now(UTC) - timedelta(minutes=2),
            completed_at=datetime.now(UTC) - timedelta(minutes=1),
        )

        resp = auth_client.get(self.URL, {"connection_id": str(other_connection.id)})

        assert resp.status_code == http_status.HTTP_200_OK
        assert _result(resp)["metadata"]["total_count"] == 0


@pytest.mark.django_db
@pytest.mark.api
class TestSyncLogDetailAPI:
    URL = "/integrations/sync-logs/"

    def detail_url(self, sync_log_id):
        return f"{self.URL}{sync_log_id}/"

    def test_read_sync_log_detail(self, auth_client, sync_log, integration_connection):
        resp = auth_client.get(self.detail_url(sync_log.id))

        assert resp.status_code == http_status.HTTP_200_OK
        data = _result(resp)
        assert data["id"] == str(sync_log.id)
        assert data["connection"] == str(integration_connection.id)
        assert data["status"] == SyncStatus.SUCCESS
        assert data["traces_fetched"] == 10
        assert data["traces_created"] == 8
        assert data["traces_updated"] == 2
        assert data["spans_synced"] == 25
        assert data["scores_synced"] == 5

    def test_read_missing_sync_log_returns_404(self, auth_client):
        resp = auth_client.get(self.detail_url(uuid.uuid4()))

        assert resp.status_code == http_status.HTTP_404_NOT_FOUND

    def test_read_without_request_organization_returns_404(
        self, api_client, user, sync_log
    ):
        api_client.force_authenticate(user=user)

        resp = api_client.get(self.detail_url(sync_log.id))

        assert resp.status_code == http_status.HTTP_404_NOT_FOUND

    def test_read_hides_log_when_connection_deleted(
        self, auth_client, sync_log, integration_connection
    ):
        integration_connection.deleted = True
        integration_connection.save(update_fields=["deleted"])

        resp = auth_client.get(self.detail_url(sync_log.id))

        assert resp.status_code == http_status.HTTP_404_NOT_FOUND

    def test_read_excludes_other_workspace_logs(
        self,
        auth_client,
        organization,
        workspace,
        user,
        encrypted_credentials,
    ):
        other_workspace = Workspace.objects.create(
            name="Other Integration Detail Workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        other_connection = IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=other_workspace,
            created_by=user,
            platform=IntegrationPlatform.LANGFUSE,
            display_name="Other Workspace Langfuse",
            host_url="https://langfuse.example.com",
            encrypted_credentials=encrypted_credentials,
            external_project_name="other-workspace-project",
            status=ConnectionStatus.ACTIVE,
            sync_interval_seconds=300,
            backfill_completed=True,
        )
        now = datetime.now(UTC)
        other_log = SyncLog.objects.create(
            connection=other_connection,
            status=SyncStatus.SUCCESS,
            started_at=now - timedelta(minutes=2),
            completed_at=now - timedelta(minutes=1),
        )

        resp = auth_client.get(self.detail_url(other_log.id))

        assert resp.status_code == http_status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# Action-only platforms (Linear, etc.) — one live row per (org, workspace)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.api
class TestActionOnlyConnectionCreate:
    """`create` semantics for ACTION_ONLY_PLATFORMS.

    Action-only platforms have org-wide credentials and no per-project
    mapping, so they're capped at one live row per (organization,
    workspace, platform) by the `uq_intconn_org_ws_action_only_active`
    partial unique constraint. A re-add must return 400 with a message
    that points the user at the edit flow, not silently update.
    """

    URL = "/integrations/connections/"

    def _payload(self, **overrides):
        data = {
            "platform": "linear",
            "host_url": "https://linear.app",
            "credentials": {"api_key": "lin_api_test_abc123"},
            "external_project_name": "Engineering",
            "backfill_option": "new_only",
        }
        data.update(overrides)
        return data

    @staticmethod
    def _mock_linear_service(mock_get_svc):
        mock_svc = MagicMock()
        mock_svc.validate_credentials.return_value = {
            "valid": True,
            "projects": [{"id": "team-1", "name": "Engineering"}],
            "total_traces": 0,
        }
        mock_get_svc.return_value = mock_svc

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_create_first_linear_succeeds(self, mock_get_svc, auth_client):
        self._mock_linear_service(mock_get_svc)

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload()),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_201_CREATED
        result = _result(resp)
        assert result["platform"] == "linear"
        assert result["status"] == "active"

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_second_linear_in_same_workspace_returns_400(
        self, mock_get_svc, auth_client, organization, workspace
    ):
        self._mock_linear_service(mock_get_svc)
        # Existing live Linear connection blocks a second create attempt.
        IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            platform="linear",
            display_name="Linear",
            host_url="https://linear.app",
            encrypted_credentials=b"existing",
            external_project_name="Engineering",
            status=ConnectionStatus.ACTIVE,
        )

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload()),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_400_message_points_to_disconnect(
        self, mock_get_svc, auth_client, organization, workspace
    ):
        self._mock_linear_service(mock_get_svc)
        IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            platform="linear",
            display_name="Linear",
            host_url="https://linear.app",
            encrypted_credentials=b"existing",
            external_project_name="Engineering",
            status=ConnectionStatus.ACTIVE,
        )

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload()),
            content_type="application/json",
        )

        body = resp.json()
        message = (body.get("result") or body.get("detail") or "").lower()
        # Don't pin the exact wording, but message must name the platform
        # and the step the Integrations page offers for it: Disconnect.
        assert "linear" in message
        assert "disconnect" in message

    @patch("integrations.views.integration_connection.get_integration_service")
    def test_soft_deleted_linear_does_not_block_create(
        self, mock_get_svc, auth_client, organization, workspace
    ):
        """Partial constraint is scoped to `deleted=False`."""
        self._mock_linear_service(mock_get_svc)
        soft_deleted = IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            platform="linear",
            display_name="Linear",
            host_url="https://linear.app",
            encrypted_credentials=b"old",
            external_project_name="Engineering",
            status=ConnectionStatus.ACTIVE,
        )
        soft_deleted.deleted = True
        soft_deleted.save(update_fields=["deleted"])

        resp = auth_client.post(
            self.URL,
            data=json.dumps(self._payload()),
            content_type="application/json",
        )

        assert resp.status_code == http_status.HTTP_201_CREATED
