from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.observation_span import EndUser
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils.helper import get_default_project_version_config

User = get_user_model()


# Columns returned by UserListQueryBuilder.build() final SELECT (plus total_count from
# the windowed counted_rows CTE). Keep this aligned with
# tracer/services/clickhouse/query_builders/user_list.py.
_USER_LIST_COLUMNS = [
    "user_id",
    "total_cost",
    "total_tokens",
    "input_tokens",
    "output_tokens",
    "num_traces",
    "num_sessions",
    "avg_session_duration",
    "avg_trace_latency",
    "num_llm_calls",
    "num_guardrails_triggered",
    "activated_at",
    "last_active",
    "num_active_days",
    "num_traces_with_errors",
    "bool_eval_pass_rate",
    "avg_output_float",
    "project_id",
    "user_id_type",
    "user_id_hash",
    "end_user_id",
    "total_count",
]


def _user_row(
    *,
    user_id,
    total_cost,
    total_tokens,
    input_tokens,
    output_tokens,
    num_traces,
    num_sessions,
    avg_session_duration,
    avg_trace_latency,
    num_llm_calls,
    num_guardrails_triggered,
    activated_at,
    last_active,
    num_active_days,
    num_traces_with_errors,
    bool_eval_pass_rate,
    avg_output_float,
    project_id,
    user_id_type,
    user_id_hash,
    end_user_id,
    total_count,
):
    """Build a dict row matching UserListQueryBuilder.build()'s SELECT columns."""
    return {
        "user_id": user_id,
        "total_cost": total_cost,
        "total_tokens": total_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "num_traces": num_traces,
        "num_sessions": num_sessions,
        "avg_session_duration": avg_session_duration,
        "avg_trace_latency": avg_trace_latency,
        "num_llm_calls": num_llm_calls,
        "num_guardrails_triggered": num_guardrails_triggered,
        "activated_at": activated_at,
        "last_active": last_active,
        "num_active_days": num_active_days,
        "num_traces_with_errors": num_traces_with_errors,
        "bool_eval_pass_rate": bool_eval_pass_rate,
        "avg_output_float": avg_output_float,
        "project_id": project_id,
        "user_id_type": user_id_type,
        "user_id_hash": user_id_hash,
        "end_user_id": end_user_id,
        "total_count": total_count,
    }


_EXECUTE_CH_PATH = (
    "tracer.services.trajectdb.query_service.TrajectDbQueryService.execute"
)


def _canonical_span_attr_filter(filter_op="equals", filter_value="alpha"):
    return {
        "column_id": "customer_tier",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


@pytest.mark.integration
@pytest.mark.core_backend
class TestUsersViewAPI(APITestCase):
    """Test cases for UsersView API endpoint"""

    def setUp(self):
        """Set up test data"""
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="test@example.com", name="Test User", password="testpass123"
        )
        self.organization = Organization.objects.create(name="Test Org")

        # Associate user with organization
        self.user.organization = self.organization
        self.user.organization_role = OrganizationRoles.OWNER
        self.user.save()

        # Create workspace
        self.workspace = Workspace.objects.create(
            name="Test Workspace",
            organization=self.organization,
            is_default=True,
            created_by=self.user,
        )

        # Set workspace context for signals
        set_workspace_context(workspace=self.workspace, organization=self.organization)

        # Authenticate the client
        self.client.force_authenticate(user=self.user)

        # Patch APIView.initial to inject workspace for all requests in this test class
        from rest_framework.views import APIView

        self.original_initial = APIView.initial
        workspace = self.workspace

        # The user reads the workspace through a current Owner membership.
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=self.user,
            organization=self.organization,
            defaults={"role": OrganizationRoles.OWNER, "level": Level.OWNER},
        )

        def initial_with_workspace(view_self, request, *args, **view_kwargs):
            # Inject workspace before view processing, and the organization
            # authentication would resolve for it.
            request.workspace = workspace
            request.organization = workspace.organization
            return self.original_initial(view_self, request, *args, **view_kwargs)

        self.workspace_patcher = patch.object(
            APIView, "initial", initial_with_workspace
        )
        self.workspace_patcher.start()

        # Test data
        self.test_project = Project.objects.create(
            name="Test Project",
            organization=self.organization,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            config=get_default_project_version_config(),
        )

        self.test_project_id = str(self.test_project.id)

        self.url = "/tracer/users/"

    def tearDown(self):
        self.workspace_patcher.stop()
        super().tearDown()


    def test_users_list_unauthenticated(self):
        """Test that unauthenticated requests are rejected"""
        # Remove authentication
        self.client.force_authenticate(user=None)

        data = {"project_id": self.test_project_id}

        response = self.client.get(self.url, data)

        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    @patch(_EXECUTE_CH_PATH)
    def test_users_list_sql_exception_handling(self, mock_get_spans):
        """Test exception handling when SQL query fails"""
        # Mock ClickHouse exception
        mock_get_spans.side_effect = Exception("Database connection error")

        data = {"project_id": self.test_project_id}

        response = self.client.get(self.url, data)

        # An arbitrary executor defect is a sanitized server failure, not a
        # client validation error. The response must still hide CH internals.
        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(
            response.data["result"],
            "User data could not be loaded",
        )
        self.assertNotIn("Database connection error", str(response.data))


@pytest.mark.integration
@pytest.mark.core_backend
class TestUserMetricsAndGraphAPI(APITestCase):
    """Test cases for User Metrics and Graph Data API endpoints"""

    def setUp(self):
        """Set up test data"""
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="test@example.com", name="Test User", password="testpass123"
        )
        self.organization = Organization.objects.create(name="Test Org")

        # Associate user with organization
        self.user.organization = self.organization
        self.user.organization_role = OrganizationRoles.OWNER
        self.user.save()

        # Create workspace
        self.workspace = Workspace.objects.create(
            name="Test Workspace",
            organization=self.organization,
            is_default=True,
            created_by=self.user,
        )

        # Set workspace context for signals
        set_workspace_context(workspace=self.workspace, organization=self.organization)

        # Authenticate the client
        self.client.force_authenticate(user=self.user)

        # Patch APIView.initial to inject workspace for all requests in this test class
        from rest_framework.views import APIView

        self.original_initial = APIView.initial
        workspace = self.workspace

        def initial_with_workspace(view_self, request, *args, **view_kwargs):
            # Inject workspace before view processing, and the organization
            # authentication would resolve for it.
            request.workspace = workspace
            request.organization = workspace.organization
            return self.original_initial(view_self, request, *args, **view_kwargs)

        self.workspace_patcher = patch.object(
            APIView, "initial", initial_with_workspace
        )
        self.workspace_patcher.start()

        # Test data
        self.test_project = Project.objects.create(
            name="Test Project",
            organization=self.organization,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            config=get_default_project_version_config(),
        )

        self.trace = Trace.objects.create(
            name="Test Trace",
            project=self.test_project,
            input="[]",
            output="LLM RESPONSE",
        )

        self.test_project_id = str(self.test_project.id)
        self.test_user_id = "user-123"
        self.base_url = "/tracer/project/"

        # Create test EndUser
        self.end_user = EndUser.objects.create(
            user_id=self.test_user_id,
            organization=self.organization,
            project=self.test_project,
        )

    def tearDown(self):
        self.workspace_patcher.stop()
        super().tearDown()

    # ============ GET USER METRICS TESTS ============


    def test_get_user_metrics_missing_project_id(self):
        """Test get_user_metrics with missing project_id"""
        url = f"{self.base_url}get_user_metrics/"
        data = {"end_user_id": str(self.end_user.id), "filters": []}

        response = self.client.post(url, data, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_id", str(response.data["result"]))

    def test_get_user_metrics_missing_user_id(self):
        """Test get_user_metrics with missing end_user_id"""
        url = f"{self.base_url}get_user_metrics/"
        data = {"project_id": self.test_project_id, "filters": []}

        response = self.client.post(url, data, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("end_user_id", str(response.data["result"]))

    @patch(_EXECUTE_CH_PATH)
    def test_get_user_metrics_sql_exception(self, mock_get_default_details):
        """Test get_user_metrics SQL exception handling"""
        mock_get_default_details.side_effect = Exception("Database error")

        url = f"{self.base_url}get_user_metrics/"
        data = {
            "end_user_id": str(self.end_user.id),
            "project_id": self.test_project_id,
            "filters": [],
        }

        response = self.client.post(url, data, format="json")

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)

    def test_get_user_metrics_unauthenticated(self):
        """Test get_user_metrics with unauthenticated user"""
        self.client.force_authenticate(user=None)

        url = f"{self.base_url}get_user_metrics/"
        data = {
            "end_user_id": str(self.end_user.id),
            "project_id": self.test_project_id,
            "filters": [],
        }

        response = self.client.post(url, data, format="json")

        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    # ============ GET USER GRAPH DATA TESTS ============
