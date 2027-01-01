"""
API Tests for Custom AI Models endpoints.

Endpoints covered:
- GET  custom-models/                    - List all custom models
- GET  custom-models/list/               - List models (simplified)
- POST custom_models/create/             - Create a custom model
- GET  custom-models/<uuid:id>/          - Get model details
- POST custom-models/<uuid:id>/          - Update model details
- POST custom_models/update-baseline/<uuid:id>/ - Update baseline
- GET  custom_models/edit/?id=<uuid>     - Get model for editing
- PATCH custom_models/edit/              - Edit model
- DELETE custom_models/delete/           - Delete models
"""

import socket
import uuid
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentic_eval.core_evals.run_prompt.available_models import (
    VERTEX_SDK_MISSING_MESSAGE,
)
from model_hub.models.ai_model import AIModel
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.metric import Metric
from model_hub.utils.custom_model_credentials import (
    API_KEY_IS_JSON_TEXT,
    API_KEY_REQUIRED,
    CREDENTIALS_NOT_AN_OBJECT,
    OPENAI_BASE_URL_MISSPELLED,
)
from model_hub.views import custom_model as custom_model_views
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.error_codes import get_error_message
from tracer.utils.otel import _custom_model_pricing

# Base URL prefix for model_hub endpoints
BASE_URL = "/model-hub"
# A synthetic Vertex AI service account key; the private key is a plain
# placeholder string.
VERTEX_SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "my-gcp-project",
    "private_key_id": "synthetic-private-key-id",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@my-gcp-project.iam.gserviceaccount.com",
    "client_id": "000000000000000000000",
    "token_uri": "https://oauth2.googleapis.com/token",
}


@pytest.mark.django_db
class CustomModelsAPITestCase(APITestCase):
    """Base test case for Custom Models API tests."""

    @classmethod
    def setUpTestData(cls):
        """Set up test data for the entire test class."""
        cls.organization = Organization.objects.create(name="Test Organization")
        cls.other_organization = Organization.objects.create(name="Other Organization")

        cls.user = User.objects.create_user(
            email="test@example.com",
            password="testpassword123",
            name="Test User",
            organization=cls.organization,
            organization_role=OrganizationRoles.OWNER,
        )

        cls.other_user = User.objects.create_user(
            email="other@example.com",
            password="testpassword123",
            name="Other User",
            organization=cls.other_organization,
            organization_role=OrganizationRoles.OWNER,
        )

        # Create workspaces for organizations (required by ensure_workspace_after_save signal)
        cls.workspace = Workspace.objects.create(
            name="Default Workspace",
            organization=cls.organization,
            is_default=True,
            created_by=cls.user,
        )
        cls.same_org_other_workspace = Workspace.objects.create(
            name="Secondary Workspace",
            organization=cls.organization,
            is_default=False,
            created_by=cls.user,
        )
        cls.other_workspace = Workspace.objects.create(
            name="Default Workspace",
            organization=cls.other_organization,
            is_default=True,
            created_by=cls.other_user,
        )
        cls.organization_membership = (
            OrganizationMembership.no_workspace_objects.create(
                user=cls.user,
                organization=cls.organization,
                role=OrganizationRoles.OWNER,
                is_active=True,
            )
        )
        cls.other_organization_membership = (
            OrganizationMembership.no_workspace_objects.create(
                user=cls.other_user,
                organization=cls.other_organization,
                role=OrganizationRoles.OWNER,
                is_active=True,
            )
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=cls.workspace,
            user=cls.user,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            organization_membership=cls.organization_membership,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=cls.same_org_other_workspace,
            user=cls.user,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            organization_membership=cls.organization_membership,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=cls.other_workspace,
            user=cls.other_user,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            organization_membership=cls.other_organization_membership,
            is_active=True,
        )

    def setUp(self):
        """Set up for each test method."""
        from conftest import WorkspaceAwareAPIClient

        self.client = WorkspaceAwareAPIClient()
        self.client.force_authenticate(user=self.user)
        self.client.set_workspace(self.workspace)
        self._model_volume_patcher = patch(
            "model_hub.views.custom_model.get_model_volume", return_value=(0, 0)
        )
        self._model_volume_patcher.start()
        # Set workspace context for API requests (used by signals)
        set_workspace_context(
            workspace=self.workspace, organization=self.organization, user=self.user
        )

    def tearDown(self):
        """Clean up workspace context after each test."""
        self.client.stop_workspace_injection()
        self._model_volume_patcher.stop()
        clear_workspace_context()

    def create_custom_model(
        self,
        user_model_id="test-model",
        provider="openai",
        input_token_cost=0.001,
        output_token_cost=0.002,
        organization=None,
        user=None,
        workspace=None,
        deleted=False,
        key_config=None,
        match_pattern="",
        match_priority=0,
    ):
        """Helper method to create a custom model."""
        org = organization or self.organization
        ws = workspace or (
            self.workspace if org == self.organization else self.other_workspace
        )
        return CustomAIModel.objects.create(
            user_model_id=user_model_id,
            provider=provider,
            input_token_cost=input_token_cost,
            output_token_cost=output_token_cost,
            organization=org,
            workspace=ws,
            user=user or self.user,
            key_config=key_config or {"key": "test-api-key"},
            deleted=deleted,
            match_pattern=match_pattern,
            match_priority=match_priority,
        )

    def create_metric_for_custom_model(self, custom_model, metric_name="test-metric"):
        ai_model = AIModel.objects.create(
            id=custom_model.id,
            user_model_id=f"ai-{custom_model.user_model_id}",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            organization=custom_model.organization,
            workspace=custom_model.workspace,
        )
        return Metric.objects.create(
            name=metric_name,
            text_prompt="Score the output.",
            model=ai_model,
            metric_type=Metric.MetricTypes.WHOLE_USER_OUTPUT,
            used_in=Metric.UsedIn.MODEL,
            datasets=[],
        )

    def assert_unknown_field(self, response, field_name):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(field_name, response.data["details"])


# =============================================================================
# List Endpoints Tests
# =============================================================================


@patch("model_hub.views.custom_model.get_model_volume", return_value=(0, 0))
class TestCustomModelsListView(CustomModelsAPITestCase):
    """Tests for GET custom-models/ endpoint."""

    def test_list_custom_models_empty(self, mock_volume):
        """Test listing models when none exist."""
        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_list_custom_models_returns_user_org_models_only(self, mock_volume):
        """Test that only models from user's organization are returned."""
        # Create model for user's org
        model1 = self.create_custom_model(user_model_id="my-model")

        # Create model for other org
        self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], str(model1.id))

    def test_list_custom_models_excludes_same_org_other_workspace(self, mock_volume):
        """Test that same-organization models in another workspace are hidden."""
        visible_model = self.create_custom_model(user_model_id="visible-model")
        hidden_model = self.create_custom_model(
            user_model_id="hidden-model",
            workspace=self.same_org_other_workspace,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {row["id"] for row in response.data["results"]}
        self.assertIn(str(visible_model.id), result_ids)
        self.assertNotIn(str(hidden_model.id), result_ids)

    def test_list_custom_models_defaults_volume_when_clickhouse_unavailable(
        self, mock_volume
    ):
        """Test model listing still succeeds if volume lookup is unavailable."""
        self.create_custom_model(user_model_id="my-model")
        mock_volume.side_effect = RuntimeError("clickhouse unavailable")

        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["volume"], 0)
        self.assertEqual(response.data["results"][0]["total_count"], 0)

    def test_list_custom_models_excludes_deleted(self, mock_volume):
        """Test that deleted models are not returned."""
        self.create_custom_model(user_model_id="active-model")
        self.create_custom_model(user_model_id="deleted-model", deleted=True)

        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["user_model_id"], "active-model")

    def test_list_custom_models_sorted_by_created_at_desc(self, mock_volume):
        """Test default sorting is by created_at descending."""
        model1 = self.create_custom_model(user_model_id="model-a")
        model2 = self.create_custom_model(user_model_id="model-b")

        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # model2 created last, should be first
        self.assertEqual(response.data["results"][0]["id"], str(model2.id))
        self.assertEqual(response.data["results"][1]["id"], str(model1.id))

    def test_list_custom_models_page_shape(self, mock_volume):
        """AI Providers reads `limit` rows a page until `next` is empty.

        frontend/src/api/model/__tests__/customModelPages.js copies this shape.
        """
        for number in range(11):
            self.create_custom_model(user_model_id=f"model-{number}")

        default = self.client.get(f"{BASE_URL}/custom-models/").data
        self.assertEqual(len(default["results"]), 10)

        first = self.client.get(f"{BASE_URL}/custom-models/?page=1&limit=6").data
        second = self.client.get(f"{BASE_URL}/custom-models/?page=2&limit=6").data

        self.assertEqual(
            {key: value for key, value in first.items() if key != "results"},
            {
                "count": 11,
                "next": "http://testserver/model-hub/custom-models/?limit=6&page=2",
                "previous": None,
                "total_pages": 2,
                "current_page": 1,
            },
        )
        self.assertIsNone(second["next"])
        self.assertEqual(
            [row["user_model_id"] for row in first["results"] + second["results"]],
            [f"model-{number}" for number in range(10, -1, -1)],
        )
        self.assertEqual(
            set(first["results"][0]),
            {
                "id",
                "created_at",
                "user_model_id",
                "match_pattern",
                "match_priority",
                "deleted",
                "provider",
                "input_token_cost",
                "output_token_cost",
                "config_json",
                "user",
                "updated_at",
                "read_only",
                "volume",
                "total_count",
            },
        )

    @patch("model_hub.views.custom_model.validate_model_working", return_value=True)
    def test_model_without_a_configuration_gets_one_from_the_card(
        self, mock_validate, mock_volume
    ):
        """An older row with no stored configuration: the card's Add sends the
        same edit as its Edit."""
        model = self.create_custom_model(user_model_id="older-model")
        CustomAIModel.objects.filter(pk=model.pk).update(key_config=None)
        row = self.client.get(f"{BASE_URL}/custom-models/").data["results"][0]
        self.assertIsNone(row["config_json"])
        self.assertFalse(row["read_only"])

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {
                "id": row["id"],
                "model_name": row["user_model_id"],
                "input_token_cost": row["input_token_cost"],
                "output_token_cost": row["output_token_cost"],
                "config_json": {"key": "new-api-key"},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self.client.get(f"{BASE_URL}/custom-models/").data["results"][0]
        self.assertEqual(set(row["config_json"]), {"key"})

    def test_list_custom_models_sort_order_asc(self, mock_volume):
        """Test sorting by user_model_id ascending."""
        self.create_custom_model(user_model_id="zebra-model")
        self.create_custom_model(user_model_id="alpha-model")

        response = self.client.get(f"{BASE_URL}/custom-models/?sort_order=asc")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"][0]["user_model_id"], "alpha-model")
        self.assertEqual(response.data["results"][1]["user_model_id"], "zebra-model")

    def test_list_custom_models_sort_order_desc(self, mock_volume):
        """Test sorting by user_model_id descending."""
        self.create_custom_model(user_model_id="alpha-model")
        self.create_custom_model(user_model_id="zebra-model")

        response = self.client.get(f"{BASE_URL}/custom-models/?sort_order=desc")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"][0]["user_model_id"], "zebra-model")
        self.assertEqual(response.data["results"][1]["user_model_id"], "alpha-model")

    def test_list_custom_models_search_query(self, mock_volume):
        """Test filtering by search query."""
        self.create_custom_model(user_model_id="gpt-4-turbo")
        self.create_custom_model(user_model_id="claude-3-opus")
        self.create_custom_model(user_model_id="gpt-3.5-turbo")

        response = self.client.get(f"{BASE_URL}/custom-models/?search_query=gpt")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 2)
        model_ids = [r["user_model_id"] for r in response.data["results"]]
        self.assertIn("gpt-4-turbo", model_ids)
        self.assertIn("gpt-3.5-turbo", model_ids)

    def test_list_custom_models_search_case_insensitive(self, mock_volume):
        """Test search is case-insensitive."""
        self.create_custom_model(user_model_id="GPT-4-Turbo")

        response = self.client.get(f"{BASE_URL}/custom-models/?search_query=gpt")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)

    def test_list_custom_models_unauthenticated(self, mock_volume):
        """Test unauthenticated request is rejected."""
        self.client.force_authenticate(user=None)

        response = self.client.get(f"{BASE_URL}/custom-models/")

        # API returns 403 Forbidden for unauthenticated requests
        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )


class TestCustomModelsSimplifiedListView(CustomModelsAPITestCase):
    """Tests for GET custom-models/list/ endpoint."""

    def test_simplified_list_returns_minimal_fields(self):
        """Test simplified list returns only id, user_model_id."""
        self.create_custom_model(user_model_id="test-model")

        response = self.client.get(f"{BASE_URL}/custom-models/list/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = response.data["results"][0]
        self.assertIn("id", result)
        self.assertIn("user_model_id", result)
        # Should not have detailed fields like input_token_cost
        self.assertNotIn("input_token_cost", result)
        self.assertNotIn("output_token_cost", result)

    def test_simplified_list_with_limit(self):
        """Test limit parameter works."""
        for i in range(5):
            self.create_custom_model(user_model_id=f"model-{i}")

        response = self.client.get(f"{BASE_URL}/custom-models/list/?limit=2")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 2)

    def test_simplified_list_with_search(self):
        """Test search_query parameter works."""
        self.create_custom_model(user_model_id="special-model")
        self.create_custom_model(user_model_id="regular-model")

        response = self.client.get(
            f"{BASE_URL}/custom-models/list/?search_query=special"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)

    def test_simplified_list_excludes_same_org_other_workspace(self):
        """Test simplified list uses the active workspace scope."""
        visible_model = self.create_custom_model(user_model_id="visible-model")
        hidden_model = self.create_custom_model(
            user_model_id="hidden-model",
            workspace=self.same_org_other_workspace,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/list/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {row["id"] for row in response.data["results"]}
        self.assertIn(str(visible_model.id), result_ids)
        self.assertNotIn(str(hidden_model.id), result_ids)


# =============================================================================
# Create Endpoint Tests
# =============================================================================


class TestCustomModelsCreateView(CustomModelsAPITestCase):
    """Tests for POST custom_models/create/ endpoint."""

    def test_create_rejects_unknown_request_fields(self):
        data = {
            "model_provider": "openai",
            "model_name": "gpt-4-turbo",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {"key": "sk-test-key"},
            "modelProvider": "legacy camel alias",
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assert_unknown_field(response, "modelProvider")

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_openai_model_success(self, mock_validate):
        """Test creating an OpenAI model successfully."""
        mock_validate.return_value = True

        data = {
            "model_provider": "openai",
            "model_name": "gpt-4-turbo",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {"key": "sk-test-key"},
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Response is wrapped: {"status": True, "result": {"status": "success", "data": {...}}}
        self.assertEqual(response.data["status"], True)
        self.assertEqual(response.data["result"]["status"], "success")
        self.assertIn("id", response.data["result"]["data"])

        # Verify model was created
        model = CustomAIModel.objects.get(id=response.data["result"]["data"]["id"])
        self.assertEqual(model.user_model_id, "gpt-4-turbo")
        self.assertEqual(model.provider, "openai")

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_model_with_zero_token_cost(self, mock_validate):
        """Self-hosted models are free, so a cost of 0 must be stored as 0."""
        mock_validate.return_value = True

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/",
            {
                "model_provider": "openai",
                "model_name": "llama-3-local",
                "input_token_cost": 0,
                "output_token_cost": 0,
                "config_json": {
                    "key": "sk-local",
                    "api_base": "https://llm.example.test/v1",
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        model = CustomAIModel.objects.get(id=response.data["result"]["data"]["id"])
        self.assertEqual(model.input_token_cost, 0)
        self.assertEqual(model.output_token_cost, 0)

    def test_create_model_missing_provider(self):
        """Test creating model without provider returns error."""
        data = {
            "model_name": "test-model",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_azure_model_missing_config(self, mock_validate):
        """Test Azure model requires proper config."""
        data = {
            "model_provider": "azure",
            "model_name": "gpt-4",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {},  # Missing required Azure fields
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_azure_model_with_valid_config(self, mock_validate):
        """Test Azure model with valid config."""
        mock_validate.return_value = True

        data = {
            "model_provider": "azure",
            "model_name": "gpt-4",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {
                "api_base": "https://my-resource.openai.azure.com",
                "api_version": "2024-02-15-preview",
                "api_key": "azure-api-key",
            },
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_bedrock_model_missing_aws_config(self, mock_validate):
        """Test Bedrock model requires AWS credentials."""
        data = {
            "model_provider": "bedrock",
            "model_name": "anthropic.claude-v2",
            "input_token_cost": 0.008,
            "output_token_cost": 0.024,
            "config_json": {},  # Missing AWS credentials
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_bedrock_model_with_valid_config(self, mock_validate):
        """Test Bedrock model with valid AWS config."""
        mock_validate.return_value = True

        data = {
            "model_provider": "bedrock",
            "model_name": "anthropic.claude-v2",
            "input_token_cost": 0.008,
            "output_token_cost": 0.024,
            "config_json": {
                "aws_access_key_id": "AKIAIOSFODNN7EXAMPLE",
                "aws_secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                "aws_region_name": "us-east-1",
            },
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_duplicate_model_name(self, mock_validate):
        """Test creating model with duplicate name returns error."""
        mock_validate.return_value = True

        # Create first model
        self.create_custom_model(user_model_id="gpt-4-turbo", provider="openai")

        # Try to create duplicate
        data = {
            "model_provider": "openai",
            "model_name": "gpt-4-turbo",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {"key": "sk-test-key"},
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_duplicate_name_in_other_workspace(self, mock_validate):
        """A name registered in another workspace of the org returns a clear 400."""
        mock_validate.return_value = True
        self.create_custom_model(
            user_model_id="shared-model",
            provider="openai",
            workspace=self.workspace,
        )
        set_workspace_context(
            workspace=self.same_org_other_workspace,
            organization=self.organization,
            user=self.user,
        )

        data = {
            "model_provider": "openai",
            "model_name": "shared-model",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {"key": "sk-test-key"},
        }

        with capture_logs() as logs:
            response = self.client.post(
                f"{BASE_URL}/custom_models/create/", data, format="json"
            )

        expected = get_error_message("MODEL_NAME_ALREADY_EXISTS")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["message"], expected)
        self.assertEqual(response.data["result"], expected)
        error_logs = [e for e in logs if e.get("log_level") in {"error", "critical"}]
        self.assertEqual(error_logs, [])
        count = CustomAIModel.no_workspace_objects.filter(
            organization=self.organization,
            user_model_id="shared-model",
        ).count()
        self.assertEqual(count, 1)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_duplicate_name_different_provider(self, mock_validate):
        """Duplicate org model names fail cleanly even when the provider differs."""
        mock_validate.return_value = True
        self.create_custom_model(
            user_model_id="shared-model",
            provider="openai",
            workspace=self.workspace,
        )
        set_workspace_context(
            workspace=self.same_org_other_workspace,
            organization=self.organization,
            user=self.user,
        )

        data = {
            "model_provider": "custom",
            "model_name": "shared-model",
            "input_token_cost": 0.0,
            "output_token_cost": 0.0,
            "config_json": {
                "api_base": "https://llm.example.test/v1",
                "api_key": "sk-custom",
            },
        }

        with capture_logs() as logs:
            response = self.client.post(
                f"{BASE_URL}/custom_models/create/", data, format="json"
            )

        expected = get_error_message("MODEL_NAME_ALREADY_EXISTS")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["message"], expected)
        error_logs = [e for e in logs if e.get("log_level") in {"error", "critical"}]
        self.assertEqual(error_logs, [])
        count = CustomAIModel.no_workspace_objects.filter(
            organization=self.organization,
            user_model_id="shared-model",
        ).count()
        self.assertEqual(count, 1)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_duplicate_name_integrity_error_race(self, mock_validate):
        """A concurrent unique-constraint hit returns the duplicate-name 400."""
        mock_validate.return_value = True
        self.create_custom_model(
            user_model_id="race-model",
            provider="openai",
            workspace=self.workspace,
        )
        set_workspace_context(
            workspace=self.same_org_other_workspace,
            organization=self.organization,
            user=self.user,
        )

        original_exists = custom_model_views._org_model_name_exists
        calls = 0

        def stale_then_real(request, model_name, *, exclude_id=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                return False
            return original_exists(request, model_name, exclude_id=exclude_id)

        data = {
            "model_provider": "openai",
            "model_name": "race-model",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {"key": "sk-test-key"},
        }

        with (
            capture_logs() as logs,
            patch.object(
                custom_model_views,
                "_org_model_name_exists",
                side_effect=stale_then_real,
            ),
        ):
            response = self.client.post(
                f"{BASE_URL}/custom_models/create/", data, format="json"
            )

        expected = get_error_message("MODEL_NAME_ALREADY_EXISTS")
        self.assertEqual(calls, 2)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["message"], expected)
        error_logs = [e for e in logs if e.get("log_level") in {"error", "critical"}]
        self.assertEqual(error_logs, [])
        count = CustomAIModel.no_workspace_objects.filter(
            organization=self.organization,
            user_model_id="race-model",
        ).count()
        self.assertEqual(count, 1)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_allows_other_org_and_deleted_names(self, mock_validate):
        """Names from another org or soft-deleted rows remain available."""
        mock_validate.return_value = True
        self.create_custom_model(
            user_model_id="other-org-shared",
            organization=self.other_organization,
            user=self.other_user,
            workspace=self.other_workspace,
        )
        self.create_custom_model(
            user_model_id="deleted-shared",
            workspace=self.same_org_other_workspace,
            deleted=True,
        )

        for model_name in ("other-org-shared", "deleted-shared"):
            response = self.client.post(
                f"{BASE_URL}/custom_models/create/",
                {
                    "model_provider": "openai",
                    "model_name": model_name,
                    "input_token_cost": 0.01,
                    "output_token_cost": 0.03,
                    "config_json": {"key": "sk-test-key"},
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_model_validation_failure(self, mock_validate):
        """Test model creation fails when validation fails."""
        mock_validate.return_value = Exception("Invalid API key")

        data = {
            "model_provider": "openai",
            "model_name": "gpt-4-turbo",
            "input_token_cost": 0.01,
            "output_token_cost": 0.03,
            "config_json": {"key": "invalid-key"},
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_vertex_ai_model_success(self, mock_validate):
        """Test creating a Vertex AI model successfully."""
        mock_validate.return_value = True

        data = {
            "model_provider": "vertex_ai",
            "model_name": "gemini-pro",
            "input_token_cost": 0.00025,
            "output_token_cost": 0.0005,
            # A flat service account key; a nested "credentials" object is
            # not a service account key and is refused.
            "config_json": {**VERTEX_SERVICE_ACCOUNT, "location": "us-central1"},
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify model name has vertex_ai prefix
        model_id = response.data["result"]["data"]["id"]
        model = CustomAIModel.objects.get(id=model_id)
        self.assertTrue(model.user_model_id.startswith("vertex_ai/"))

    @patch("model_hub.views.custom_model.vertex_ai_sdk_available", return_value=False)
    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_vertex_partner_model_without_the_sdk_is_refused(
        self, mock_validate, _sdk
    ):
        """An image without the gcp extra cannot call Vertex partner models."""
        data = {
            "model_provider": "vertex_ai",
            # Prefixed with vertex_ai/ by the view before the check.
            "model_name": "claude-3-5-sonnet-v2@20241022",
            "input_token_cost": 0.003,
            "output_token_cost": 0.015,
            # Valid credentials, so the refusal can only come from the SDK check.
            "config_json": {**VERTEX_SERVICE_ACCOUNT, "location": "us-east5"},
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["result"], VERTEX_SDK_MISSING_MESSAGE)
        mock_validate.assert_not_called()
        self.assertFalse(
            CustomAIModel.objects.filter(
                user_model_id="vertex_ai/claude-3-5-sonnet-v2@20241022"
            ).exists()
        )

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_vertex_ai_model_missing_config(self, mock_validate):
        """Test Vertex AI model requires config_json."""
        data = {
            "model_provider": "vertex_ai",
            "model_name": "gemini-pro",
            "input_token_cost": 0.00025,
            "output_token_cost": 0.0005,
            "config_json": {},  # Empty config
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_custom_provider_model_success(self, mock_validate):
        """Test creating a custom provider model."""
        mock_validate.return_value = True

        data = {
            "model_provider": "custom",
            "model_name": "my-custom-model",
            "input_token_cost": 0.001,
            "output_token_cost": 0.002,
            "config_json": {
                "api_base": "https://my-custom-api.com/v1",
                "api_key": "custom-key",
            },
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_refuses_json_text_as_the_api_key(self, mock_validate):
        """Mistyped JSON sent as the key is refused before any provider call.

        Its api_base is only text inside the key, so the check would send a
        private server's key to the provider's own address. The first is what
        the page sent for pasted credentials with a comma too many.
        """
        for key in (
            '{"key":"synthetic","api_base":"http://private-host/v1",}',
            ' {"key":"synthetic","api_base":"http://private-host/v1"}',
            '["synthetic"]',
        ):
            with self.subTest(key=key):
                response = self.client.post(
                    f"{BASE_URL}/custom_models/create/",
                    {
                        "model_provider": "openai",
                        "model_name": "mistyped-model",
                        "input_token_cost": 0,
                        "output_token_cost": 0,
                        "config_json": {"key": key},
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["message"], API_KEY_IS_JSON_TEXT)
        mock_validate.assert_not_called()
        self.assertFalse(
            CustomAIModel.objects.filter(user_model_id="mistyped-model").exists()
        )

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_says_when_the_credentials_are_no_json_object(self, mock_validate):
        """The page sent unreadable AWS and Azure credentials as one text."""
        text = (
            '{"aws_access_key_id":"a","aws_secret_access_key":"b",'
            '"aws_region_name":"us-east-1",}'
        )
        for provider in ("bedrock", "sagemaker", "azure", "openai", "custom"):
            with self.subTest(provider=provider):
                response = self.client.post(
                    f"{BASE_URL}/custom_models/create/",
                    {
                        "model_provider": provider,
                        "model_name": "anthropic.synthetic-model",
                        "input_token_cost": 0,
                        "output_token_cost": 0,
                        "config_json": text,
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["message"], CREDENTIALS_NOT_AN_OBJECT)
        mock_validate.assert_not_called()

    def _create_own_endpoint(self, address):
        """Create through the real check, with ``address`` as the host's IP.

        The payload is the one the Configure Custom Model form sends. Returns
        the response and the mocked connection pool."""
        answer = MagicMock(status=200, headers={})
        answer.read1.side_effect = [
            b'{"choices":[{"message":{"role":"assistant","content":"Sunny."}}]}',
            b"",
        ]
        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
                ],
            ),
            patch("model_hub.services.custom_endpoint._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.return_value = answer
            response = self.client.post(
                f"{BASE_URL}/custom_models/create/",
                {
                    "model_provider": "custom",
                    "model_name": "own-endpoint-model",
                    "input_token_cost": 1,
                    "output_token_cost": 2,
                    "config_json": {
                        "headers": {},
                        "api_base": "http://llm.example/v1/chat/completions",
                        "custom_provider": True,
                    },
                },
                format="json",
            )
        return response, open_pool

    def test_create_own_endpoint_on_a_public_address(self):
        response, open_pool = self._create_own_endpoint("93.184.216.34")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            open_pool.return_value.request.call_args.args,
            ("POST", "/v1/chat/completions"),
        )
        self.assertTrue(
            CustomAIModel.objects.filter(user_model_id="own-endpoint-model").exists()
        )

    def test_create_own_endpoint_on_a_private_address_says_why_not(self):
        response, open_pool = self._create_own_endpoint("10.20.30.40")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must be a public address", response.data["message"])
        self.assertNotIn("llm.example", response.data["message"])
        self.assertNotIn("10.20.30.40", response.data["message"])
        open_pool.assert_not_called()

    @patch("model_hub.utils.utils.post_custom_endpoint")
    def test_create_custom_provider_base_url_404_asks_for_full_endpoint(
        self, mock_post
    ):
        """A /v1 base that 404s says to use the full chat-completions URL.

        The check POSTs to api_base as given, as the model's own calls do, so a
        bare /v1 base 404s; the raw requests error left the user guessing.
        """
        api_base = "http://mock-llm:8080/v1"
        not_found = requests.Response()
        not_found.status_code = 404
        not_found.reason = "Not Found"
        not_found.url = api_base
        mock_post.return_value = not_found

        # The payload the Configure Custom Model form sends.
        data = {
            "model_provider": "custom",
            "model_name": "my-custom-model",
            "input_token_cost": 0,
            "output_token_cost": 0,
            "config_json": {
                "headers": {"x_api_key": "custom-key"},
                "api_base": api_base,
                "custom_provider": True,
            },
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(mock_post.call_args.kwargs["url"], api_base)
        message = response.data["message"]
        self.assertNotIn(api_base, message)
        self.assertIn("Custom model endpoint answered 404 Not Found.", message)
        self.assertIn("full chat-completions URL", message)
        self.assertIn("/v1/chat/completions", message)
        self.assertFalse(
            CustomAIModel.objects.filter(user_model_id="my-custom-model").exists()
        )

    @patch("model_hub.utils.utils.post_custom_endpoint")
    def test_create_custom_provider_full_url_404_names_the_model(self, mock_post):
        """A 404 from the full URL also points at the model name.

        OpenAI-compatible servers answer 404 for an unknown model too, so the
        message must not blame only the URL. It never repeats the body.
        """
        api_base = "http://mock-llm:8080/v1/chat/completions"
        not_found = requests.Response()
        not_found.status_code = 404
        not_found.reason = ""  # the server sent no reason phrase
        not_found._content = b"internal-body-marker"
        not_found.url = api_base
        mock_post.return_value = not_found

        data = {
            "model_provider": "custom",
            "model_name": "my-custom-model",
            "input_token_cost": 0,
            "output_token_cost": 0,
            "config_json": {
                "headers": {"x_api_key": "custom-key"},
                "api_base": api_base,
                "custom_provider": True,
            },
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        message = response.data["message"]
        self.assertIn("answered 404 Not Found.", message)
        self.assertIn("full chat-completions URL", message)
        self.assertIn("my-custom-model", message)
        self.assertNotIn("internal-body-marker", message)
        self.assertFalse(
            CustomAIModel.objects.filter(user_model_id="my-custom-model").exists()
        )

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_sagemaker_model_success(self, mock_validate):
        """Test creating a SageMaker model."""
        mock_validate.return_value = True

        data = {
            "model_provider": "sagemaker",
            "model_name": "my-sagemaker-endpoint",
            "input_token_cost": 0.001,
            "output_token_cost": 0.002,
            "config_json": {
                "aws_access_key_id": "AKIAIOSFODNN7EXAMPLE",
                "aws_secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                "aws_region_name": "us-west-2",
            },
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_sagemaker_model_missing_aws_config(self, mock_validate):
        """Test SageMaker model requires AWS credentials."""
        data = {
            "model_provider": "sagemaker",
            "model_name": "my-sagemaker-endpoint",
            "input_token_cost": 0.001,
            "output_token_cost": 0.002,
            "config_json": {},  # Missing AWS credentials
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_create_openai_model_with_custom_base_url(self, mock_validate):
        """Test creating OpenAI-compatible model with custom base URL."""
        mock_validate.return_value = True

        data = {
            "model_provider": "openai",
            "model_name": "local-llama",
            "input_token_cost": 0.0,
            "output_token_cost": 0.0,
            "config_json": {
                "key": "not-needed",
                "api_base": "https://llm.example.test/v1",
            },
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)


# =============================================================================
# Details Endpoint Tests
# =============================================================================


class TestCustomModelsDetailsView(CustomModelsAPITestCase):
    """Tests for GET/POST custom-models/<uuid:id>/ endpoint."""

    def test_get_model_details_success(self):
        """Test getting model details successfully."""
        model = self.create_custom_model(
            user_model_id="test-model",
            input_token_cost=0.01,
            output_token_cost=0.03,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/{model.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["user_model_id"], "test-model")
        self.assertEqual(response.data["input_token_cost"], 0.01)
        self.assertEqual(response.data["output_token_cost"], 0.03)

    def test_get_model_details_not_found(self):
        """Test getting non-existent model returns 404."""
        fake_id = uuid.uuid4()

        response = self.client.get(f"{BASE_URL}/custom-models/{fake_id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_model_details_other_org(self):
        """Test cannot get model from another organization."""
        model = self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/{model.id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_model_details_same_org_other_workspace(self):
        """Test cannot get a same-organization model from another workspace."""
        model = self.create_custom_model(
            user_model_id="other-workspace-model",
            workspace=self.same_org_other_workspace,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/{model.id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_model_details_success(self):
        """Test updating model details via POST."""
        model = self.create_custom_model(
            user_model_id="old-name",
            input_token_cost=0.01,
            output_token_cost=0.02,
        )

        data = {
            "model_name": "new-name",
            "input_token_cost": 0.02,
            "output_token_cost": 0.04,
        }

        response = self.client.post(
            f"{BASE_URL}/custom-models/{model.id}/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify data was actually saved
        model.refresh_from_db()
        self.assertEqual(model.user_model_id, "new-name")
        self.assertEqual(model.input_token_cost, 0.02)
        self.assertEqual(model.output_token_cost, 0.04)

    def test_update_model_details_rejects_unknown_request_fields(self):
        model = self.create_custom_model()

        response = self.client.post(
            f"{BASE_URL}/custom-models/{model.id}/",
            {"model_name": "new-name", "modelName": "legacy camel alias"},
            format="json",
        )

        self.assert_unknown_field(response, "modelName")

    def test_update_model_details_not_found(self):
        """Test updating non-existent model returns 404."""
        fake_id = uuid.uuid4()

        data = {
            "model_name": "new-name",
            "input_token_cost": 0.02,
            "output_token_cost": 0.04,
        }

        response = self.client.post(
            f"{BASE_URL}/custom-models/{fake_id}/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_model_details_other_org(self):
        """Test cannot update model from another organization."""
        other_model = self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        data = {
            "model_name": "hacked-name",
            "input_token_cost": 0.02,
            "output_token_cost": 0.04,
        }

        response = self.client.post(
            f"{BASE_URL}/custom-models/{other_model.id}/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Verify model was not modified
        other_model.refresh_from_db()
        self.assertEqual(other_model.user_model_id, "other-model")

    def test_update_model_details_same_org_other_workspace(self):
        """Test cannot update a same-organization model from another workspace."""
        hidden_model = self.create_custom_model(
            user_model_id="other-workspace-model",
            workspace=self.same_org_other_workspace,
        )

        response = self.client.post(
            f"{BASE_URL}/custom-models/{hidden_model.id}/",
            {"model_name": "hacked-name"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        hidden_model = CustomAIModel.no_workspace_objects.get(id=hidden_model.id)
        self.assertEqual(hidden_model.user_model_id, "other-workspace-model")

    def test_update_model_details_partial_update(self):
        """Test partial update only changes specified fields."""
        model = self.create_custom_model(
            user_model_id="original-name",
            input_token_cost=0.01,
            output_token_cost=0.02,
        )

        # Only update input_token_cost
        data = {
            "input_token_cost": 0.05,
        }

        response = self.client.post(
            f"{BASE_URL}/custom-models/{model.id}/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify only input_token_cost changed
        model.refresh_from_db()
        self.assertEqual(model.input_token_cost, 0.05)
        self.assertEqual(model.user_model_id, "original-name")  # unchanged
        self.assertEqual(model.output_token_cost, 0.02)  # unchanged

    def test_update_model_details_with_null_key_config(self):
        """Test updating a model whose optional key config is unset."""
        model = CustomAIModel.objects.create(
            user_model_id="null-key-config-model",
            provider="openai",
            input_token_cost=0.01,
            output_token_cost=0.02,
            organization=self.organization,
            workspace=self.workspace,
            user=self.user,
            key_config=None,
            deleted=False,
        )

        response = self.client.post(
            f"{BASE_URL}/custom-models/{model.id}/",
            {"input_token_cost": 0.05},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        model.refresh_from_db()
        self.assertEqual(model.input_token_cost, 0.05)
        self.assertEqual(model.user_model_id, "null-key-config-model")
        self.assertIsNone(model.key_config)

        # A rename keeps the saved credentials, which are checked again; with
        # none saved the model could only run on the environment's
        # credentials, so the rename is refused and nothing changes.
        response = self.client.post(
            f"{BASE_URL}/custom-models/{model.id}/",
            {"model_name": "null-key-config-model-updated"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(API_KEY_REQUIRED, str(response.data))
        model.refresh_from_db()
        self.assertEqual(model.user_model_id, "null-key-config-model")
        self.assertIsNone(model.key_config)

    def test_update_model_details_duplicate_name(self):
        """Test cannot update to a name that already exists."""
        self.create_custom_model(user_model_id="existing-name")
        model = self.create_custom_model(user_model_id="my-model")

        data = {
            "model_name": "existing-name",
        }

        response = self.client.post(
            f"{BASE_URL}/custom-models/{model.id}/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_model_details_duplicate_name_in_other_workspace(self):
        """Renaming to a name used in another workspace returns a clear 400."""
        self.create_custom_model(
            user_model_id="existing-name",
            workspace=self.workspace,
        )
        model = self.create_custom_model(
            user_model_id="other-ws-model",
            workspace=self.same_org_other_workspace,
        )
        self.client.set_workspace(self.same_org_other_workspace)
        set_workspace_context(
            workspace=self.same_org_other_workspace,
            organization=self.organization,
            user=self.user,
        )

        response = self.client.post(
            f"{BASE_URL}/custom-models/{model.id}/",
            {"model_name": "existing-name"},
            format="json",
        )

        expected = get_error_message("MODEL_NAME_IS_USED")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["message"], expected)
        saved = CustomAIModel.no_workspace_objects.get(id=model.id)
        self.assertEqual(saved.user_model_id, "other-ws-model")


# =============================================================================
# Update Baseline Endpoint Tests
# =============================================================================


class TestUpdateBaselineView(CustomModelsAPITestCase):
    """Tests for POST custom_models/update-baseline/<uuid:id>/ endpoint."""

    def test_update_baseline_success(self):
        """Test updating baseline successfully."""
        model = self.create_custom_model()

        data = {
            "environment": "production",
            "model_version": "v2.0",
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-baseline/{model.id}/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "success")
        saved_model = CustomAIModel.objects.get(id=model.id)
        self.assertEqual(saved_model.baseline_model_environment, "Production")
        self.assertEqual(saved_model.baseline_model_version, "v2.0")

    def test_update_baseline_rejects_unknown_request_fields(self):
        model = self.create_custom_model()

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-baseline/{model.id}/",
            {
                "environment": "production",
                "model_version": "v2.0",
                "modelVersion": "legacy camel alias",
            },
            format="json",
        )

        self.assert_unknown_field(response, "modelVersion")

    def test_update_baseline_not_found(self):
        """Test updating baseline for non-existent model."""
        fake_id = uuid.uuid4()

        data = {
            "environment": "production",
            "model_version": "v2.0",
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-baseline/{fake_id}/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_baseline_other_org(self):
        """Test cannot update baseline for another organization's model."""
        other_model = self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        data = {
            "environment": "hacked",
            "model_version": "v666",
        }

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-baseline/{other_model.id}/",
            data,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_baseline_same_org_other_workspace(self):
        """Test cannot update baseline for a same-organization hidden workspace."""
        hidden_model = self.create_custom_model(
            user_model_id="hidden-baseline-model",
            workspace=self.same_org_other_workspace,
        )

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-baseline/{hidden_model.id}/",
            {"environment": "Production", "model_version": "v-hidden"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        hidden_model = CustomAIModel.no_workspace_objects.get(id=hidden_model.id)
        self.assertIsNone(hidden_model.baseline_model_environment)
        self.assertIsNone(hidden_model.baseline_model_version)


class TestUpdateDefaultMetricView(CustomModelsAPITestCase):
    """Tests for POST custom_models/update-metric/<uuid:id>/ endpoint."""

    def test_update_metric_success_persists_default_metric(self):
        """Test default metric update persists on the custom model."""
        model = self.create_custom_model()
        metric = self.create_metric_for_custom_model(model)

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-metric/{model.id}/",
            {"metric_id": str(metric.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        saved_model = CustomAIModel.objects.get(id=model.id)
        self.assertEqual(saved_model.default_metric_id, metric.id)

    def test_update_metric_missing_metric_returns_not_found(self):
        """Test missing metrics return a contract 404 instead of a server error."""
        model = self.create_custom_model()

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-metric/{model.id}/",
            {"metric_id": str(uuid.uuid4())},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        saved_model = CustomAIModel.objects.get(id=model.id)
        self.assertIsNone(saved_model.default_metric_id)

    def test_update_metric_same_org_other_workspace_model_returns_not_found(self):
        """Test hidden workspace custom models cannot be assigned a metric."""
        hidden_model = self.create_custom_model(
            user_model_id="hidden-metric-model",
            workspace=self.same_org_other_workspace,
        )
        metric = self.create_metric_for_custom_model(hidden_model)

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-metric/{hidden_model.id}/",
            {"metric_id": str(metric.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        hidden_model = CustomAIModel.no_workspace_objects.get(id=hidden_model.id)
        self.assertIsNone(hidden_model.default_metric_id)

    def test_update_metric_rejects_unknown_request_fields(self):
        response = self.client.post(
            f"{BASE_URL}/custom_models/update-metric/{uuid.uuid4()}/",
            {
                "metric_id": str(uuid.uuid4()),
                "metricId": "legacy camel alias",
            },
            format="json",
        )

        self.assert_unknown_field(response, "metricId")


# =============================================================================
# Edit Endpoint Tests
# =============================================================================


class TestEditCustomModelView(CustomModelsAPITestCase):
    """Tests for GET/PATCH custom_models/edit/ endpoint."""

    def test_get_edit_model_success(self):
        """Test getting model for editing."""
        model = self.create_custom_model(
            user_model_id="test-model",
            provider="openai",
            input_token_cost=0.01,
            output_token_cost=0.03,
        )

        response = self.client.get(f"{BASE_URL}/custom_models/edit/?id={model.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Response is wrapped: {"status": True, "result": {"model_name": ..., ...}}
        self.assertEqual(response.data["result"]["model_name"], "test-model")
        self.assertEqual(response.data["result"]["model_provider"], "openai")

    def test_get_edit_model_missing_id(self):
        """Test getting model without ID returns error."""
        response = self.client.get(f"{BASE_URL}/custom_models/edit/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_edit_model_not_found(self):
        """Test getting non-existent model for editing."""
        fake_id = uuid.uuid4()

        response = self.client.get(f"{BASE_URL}/custom_models/edit/?id={fake_id}")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_edit_model_other_org(self):
        """Test cannot get another organization's model for editing."""
        other_model = self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        response = self.client.get(
            f"{BASE_URL}/custom_models/edit/?id={other_model.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_get_edit_model_same_org_other_workspace(self):
        """Test cannot get edit data for a same-organization hidden workspace."""
        hidden_model = self.create_custom_model(
            user_model_id="hidden-edit-model",
            workspace=self.same_org_other_workspace,
        )

        response = self.client.get(
            f"{BASE_URL}/custom_models/edit/?id={hidden_model.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_edit_model_success(self, mock_validate):
        """Test patching model successfully."""
        mock_validate.return_value = True

        model = self.create_custom_model(
            user_model_id="old-name",
            input_token_cost=0.01,
            output_token_cost=0.02,
        )

        data = {
            "id": str(model.id),
            "model_name": "new-name",
            "input_token_cost": 0.02,
            "output_token_cost": 0.04,
            "config_json": {"key": "new-api-key"},
        }

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify update
        model.refresh_from_db()
        self.assertEqual(model.user_model_id, "new-name")
        self.assertEqual(model.input_token_cost, 0.02)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_edit_refuses_json_text_as_the_api_key(self, mock_validate):
        """A mistyped JSON is not saved over the working key."""
        model = self.create_custom_model(user_model_id="keeps-its-key")
        original_key_config = model.key_config.copy()
        text = '{"key":"synthetic","api_base":"http://private-host/v1",}'

        for change in ({"key": text}, {"config_json": {"key": text}}):
            with self.subTest(change=change):
                response = self.client.patch(
                    f"{BASE_URL}/custom_models/edit/",
                    {"id": str(model.id), **change},
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["message"], API_KEY_IS_JSON_TEXT)
        mock_validate.assert_not_called()
        saved_model = CustomAIModel.objects.get(id=model.id)
        self.assertEqual(saved_model.key_config, original_key_config)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_an_openai_address_named_apibase_is_refused(self, mock_validate):
        """An OpenAI call reads ``api_base``; ``apiBase`` would be dropped and
        the private server's key sent to OpenAI's own address. The answer is the
        same whether or not the deployment allows private addresses."""
        model = self.create_custom_model(user_model_id="keeps-its-address")
        original_key_config = model.key_config.copy()
        config = {"key": "synthetic", "apiBase": "http://private-host/v1"}

        for private_allowed in (True, False):
            with (
                self.subTest(private_allowed=private_allowed),
                patch(
                    "model_hub.utils.custom_model_credentials"
                    ".private_model_endpoints_allowed",
                    return_value=private_allowed,
                ),
            ):
                created = self.client.post(
                    f"{BASE_URL}/custom_models/create/",
                    {
                        "model_provider": "openai",
                        "model_name": "misspelled-address",
                        "input_token_cost": 0,
                        "output_token_cost": 0,
                        "config_json": config,
                    },
                    format="json",
                )
                edited = self.client.patch(
                    f"{BASE_URL}/custom_models/edit/",
                    {"id": str(model.id), "config_json": config},
                    format="json",
                )

                for response in (created, edited):
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertEqual(
                        response.data["message"], OPENAI_BASE_URL_MISSPELLED
                    )
        mock_validate.assert_not_called()
        self.assertFalse(
            CustomAIModel.objects.filter(user_model_id="misspelled-address").exists()
        )
        saved_model = CustomAIModel.objects.get(id=model.id)
        self.assertEqual(saved_model.key_config, original_key_config)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_edit_model_partial_cost_update_preserves_existing_fields(
        self, mock_validate
    ):
        """Test patching one cost does not clear the other cost or key config."""
        model = self.create_custom_model(
            user_model_id="cost-only",
            input_token_cost=0.01,
            output_token_cost=0.02,
        )
        original_key_config = model.key_config.copy()

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {
                "id": str(model.id),
                "input_token_cost": 0.05,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_validate.assert_not_called()
        model.refresh_from_db()
        self.assertEqual(model.input_token_cost, 0.05)
        self.assertEqual(model.output_token_cost, 0.02)
        saved_model = CustomAIModel.objects.get(id=model.id)
        self.assertEqual(saved_model.key_config, original_key_config)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_edit_model_preserves_custom_config_after_validation(
        self, mock_validate
    ):
        """Test custom provider validation cannot mutate the config that is saved."""

        def mutate_validation_config(model_name, api_key, provider):
            del model_name, provider
            api_key.pop("api_base")
            api_key.pop("headers")
            return "ok"

        mock_validate.side_effect = mutate_validation_config
        model = self.create_custom_model(
            user_model_id="custom-model",
            provider="custom",
            key_config={
                "api_base": "https://old.example.test/chat",
                "headers": {"x_api_key": "old-key"},
                "custom_provider": True,
            },
        )
        config_json = {
            "api_base": "https://new.example.test/chat",
            "headers": {"x_api_key": "new-key"},
            "custom_provider": True,
        }

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {
                "id": str(model.id),
                "config_json": config_json,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        saved_model = CustomAIModel.objects.get(id=model.id)
        self.assertEqual(saved_model.actual_json, config_json)

    def test_patch_edit_model_rejects_unknown_request_fields(self):
        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {
                "id": str(uuid.uuid4()),
                "model_name": "new-name",
                "modelName": "legacy camel alias",
            },
            format="json",
        )

        self.assert_unknown_field(response, "modelName")

    def test_patch_edit_model_missing_id(self):
        """Test patching model without ID returns error."""
        data = {
            "model_name": "new-name",
        }

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_edit_model_validation_failure(self, mock_validate):
        """Test patching model fails when validation fails."""
        mock_validate.return_value = Exception("Invalid key")

        model = self.create_custom_model()

        data = {
            "id": str(model.id),
            "config_json": {"key": "invalid-key"},
        }

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.vertex_ai_sdk_available", return_value=False)
    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_new_credentials_for_an_sdk_only_vertex_model_are_refused(
        self, mock_validate, _sdk
    ):
        """New credentials are validated with a call the image cannot make."""
        mock_validate.return_value = True
        model = self.create_custom_model(
            user_model_id="vertex_ai/meta/llama3-405b-instruct-maas",
            provider="vertex_ai",
            input_token_cost=0.01,
        )

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {
                "id": str(model.id),
                "input_token_cost": 0.05,
                "config_json": dict(VERTEX_SERVICE_ACCOUNT),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["result"], VERTEX_SDK_MISSING_MESSAGE)
        mock_validate.assert_not_called()
        model.refresh_from_db()
        self.assertEqual(model.input_token_cost, 0.01)

        # Without new credentials there is nothing to call: costs still save.
        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {"id": str(model.id), "input_token_cost": 0.05},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        model.refresh_from_db()
        self.assertEqual(model.input_token_cost, 0.05)

    def test_patch_edit_model_not_found(self):
        """Test patching non-existent model."""
        fake_id = uuid.uuid4()

        data = {
            "id": str(fake_id),
            "model_name": "new-name",
        }

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_edit_model_other_org(self, mock_validate):
        """Test cannot patch another organization's model."""
        mock_validate.return_value = True

        other_model = self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        data = {
            "id": str(other_model.id),
            "model_name": "hacked-name",
            "config_json": {"key": "hacked-key"},
        }

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Verify model was not modified
        other_model.refresh_from_db()
        self.assertEqual(other_model.user_model_id, "other-model")

    @patch("model_hub.views.custom_model.validate_model_working")
    def test_patch_edit_model_same_org_other_workspace(self, mock_validate):
        """Test cannot patch a same-organization hidden workspace model."""
        mock_validate.return_value = True
        hidden_model = self.create_custom_model(
            user_model_id="hidden-edit-model",
            workspace=self.same_org_other_workspace,
        )

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {"id": str(hidden_model.id), "model_name": "hacked-name"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        hidden_model = CustomAIModel.no_workspace_objects.get(id=hidden_model.id)
        self.assertEqual(hidden_model.user_model_id, "hidden-edit-model")

    def test_patch_edit_model_duplicate_name_in_other_workspace(self):
        """Patching to a name used in another workspace returns a clear 400."""
        self.create_custom_model(
            user_model_id="existing-name",
            workspace=self.workspace,
        )
        model = self.create_custom_model(
            user_model_id="other-ws-model",
            workspace=self.same_org_other_workspace,
        )
        self.client.set_workspace(self.same_org_other_workspace)
        set_workspace_context(
            workspace=self.same_org_other_workspace,
            organization=self.organization,
            user=self.user,
        )

        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {"id": str(model.id), "model_name": "existing-name"},
            format="json",
        )

        expected = get_error_message("MODEL_NAME_ALREADY_EXISTS")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["message"], expected)
        saved = CustomAIModel.no_workspace_objects.get(id=model.id)
        self.assertEqual(saved.user_model_id, "other-ws-model")


# =============================================================================
# Delete Endpoint Tests
# =============================================================================


class TestDeleteCustomModelView(CustomModelsAPITestCase):
    """Tests for DELETE custom_models/delete/ endpoint."""

    def test_delete_rejects_unknown_request_fields(self):
        response = self.client.delete(
            f"{BASE_URL}/custom_models/delete/",
            {"ids": [], "modelIds": ["legacy camel alias"]},
            format="json",
        )

        self.assert_unknown_field(response, "modelIds")

    def test_delete_single_model_success(self):
        """Test deleting a single model."""
        model = self.create_custom_model()

        data = {"ids": [str(model.id)]}

        response = self.client.delete(
            f"{BASE_URL}/custom_models/delete/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify soft delete
        model.refresh_from_db()
        self.assertTrue(model.deleted)

    def test_delete_multiple_models_success(self):
        """Test deleting multiple models."""
        model1 = self.create_custom_model(user_model_id="model-1")
        model2 = self.create_custom_model(user_model_id="model-2")

        data = {"ids": [str(model1.id), str(model2.id)]}

        response = self.client.delete(
            f"{BASE_URL}/custom_models/delete/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify both soft deleted
        model1.refresh_from_db()
        model2.refresh_from_db()
        self.assertTrue(model1.deleted)
        self.assertTrue(model2.deleted)

    def test_delete_empty_ids_list(self):
        """Test deleting with empty IDs list."""
        data = {"ids": []}

        response = self.client.delete(
            f"{BASE_URL}/custom_models/delete/", data, format="json"
        )

        # Should succeed (no-op)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_deleted_models_not_in_list(self):
        """Test deleted models don't appear in list."""
        model = self.create_custom_model(user_model_id="to-delete")

        # Delete the model
        self.client.delete(
            f"{BASE_URL}/custom_models/delete/",
            {"ids": [str(model.id)]},
            format="json",
        )

        # Verify not in list
        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)


# The bodies the Add Model form of Settings > AI Providers sends, as captured by
# frontend/src/pages/dashboard/settings/__tests__/AddCustomModal.patterns.test.jsx,
# and the configuration a person then pastes into the model's card to change it.
_AWS_CONFIG = {
    "aws_access_key_id": "synthetic-access-key-id",
    "aws_secret_access_key": "synthetic-secret-access-key",
    "aws_region_name": "us-east-1",
}
SETTINGS_PAGE_MODELS = {
    "openai": (
        "openai",
        "gpt-4o",
        {"key": "synthetic-openai-key", "api_base": ""},
        {"key": "synthetic-new-openai-key"},
    ),
    "openai_compatible": (
        "openai",
        "local-llama",
        {
            "key": "synthetic-openai-key",
            "api_base": "https://llm.example.test/v1",
        },
        {
            "key": "synthetic-new-openai-key",
            "api_base": "https://llm.example.test/v1",
        },
    ),
    "bedrock": (
        "bedrock",
        "anthropic.claude-3-5-sonnet-20240620-v1:0",
        _AWS_CONFIG,
        {**_AWS_CONFIG, "aws_region_name": "eu-west-1"},
    ),
    "sagemaker": (
        "sagemaker",
        "my-endpoint",
        _AWS_CONFIG,
        {**_AWS_CONFIG, "aws_region_name": "eu-west-1"},
    ),
    "vertex_ai": (
        "vertex_ai",
        "gemini-2.0-flash",
        {**VERTEX_SERVICE_ACCOUNT, "location": "us-central1"},
        {**VERTEX_SERVICE_ACCOUNT, "location": "europe-west4"},
    ),
    "azure_foundry": (
        "azure",
        "my-deployment",
        {
            "api_base": "https://my-resource.services.ai.azure.com",
            "api_key": "synthetic-azure-key",
            "azure_endpoint_type": "foundry",
        },
        {
            "api_base": "https://my-resource.services.ai.azure.com",
            "api_key": "synthetic-new-azure-key",
            "azure_endpoint_type": "foundry",
        },
    ),
    "azure_legacy": (
        "azure",
        "my-deployment",
        {
            "api_base": "https://my-resource.openai.azure.com",
            "api_version": "2024-06-01",
            "api_key": "synthetic-azure-key",
            "azure_endpoint_type": "legacy",
        },
        {
            "api_base": "https://my-resource.openai.azure.com",
            "api_version": "2024-10-21",
            "api_key": "synthetic-azure-key",
            "azure_endpoint_type": "legacy",
        },
    ),
    "custom": (
        "custom",
        "my-custom-model",
        {
            "headers": {"x_api_key": "synthetic-header-key"},
            "api_base": "https://my-host.example.test/v1/chat/completions",
            "custom_provider": True,
        },
        {
            "headers": {"x_api_key": "synthetic-new-header-key"},
            "api_base": "https://my-host.example.test/v1/chat/completions",
            "custom_provider": True,
        },
    ),
}


@patch("model_hub.views.custom_model.validate_model_working", return_value="ok")
class TestSettingsPageCustomModelFlow(CustomModelsAPITestCase):
    """What Settings > AI Providers does with a custom model, from its own
    requests: create, list, change prices, change the configuration, delete."""

    def _only_row(self):
        response = self.client.get(f"{BASE_URL}/custom-models/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        return response.data["results"][0]

    def _follow(self, kind):
        provider, name, config, new_config = SETTINGS_PAGE_MODELS[kind]
        create = {
            "model_name": name,
            "model_provider": provider,
            "input_token_cost": 0,
            "output_token_cost": 1.5,
            "config_json": config,
        }
        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", create, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        row = self._only_row()
        self.assertTrue(row["user_model_id"].endswith(name))
        self.assertEqual(row["provider"], provider)
        self.assertEqual((row["input_token_cost"], row["output_token_cost"]), (0, 1.5))
        self.assertFalse(row["read_only"])
        self.assertNotIn("synthetic", str(row["config_json"].values()))
        # Created without a pattern: the model prices its own name only.
        self.assertEqual((row["match_pattern"], row["match_priority"]), ("", 0))

        # Edit prices > Save prices.
        prices = {"id": row["id"], "input_token_cost": 2, "output_token_cost": 5}
        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/", prices, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = self._only_row()
        self.assertEqual((row["input_token_cost"], row["output_token_cost"]), (2, 5))
        response = self.client.get(f"{BASE_URL}/custom_models/{row['id']}/prices/")
        self.assertEqual(
            [
                (price["input_token_cost"], price["output_token_cost"])
                for price in response.data["result"]
            ],
            [(0, 1.5), (2, 5)],
        )

        # The pencil on the card's configuration > Save.
        change = {
            "model_name": row["user_model_id"],
            "input_token_cost": row["input_token_cost"],
            "output_token_cost": row["output_token_cost"],
            "id": row["id"],
            "config_json": new_config,
        }
        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/", change, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        saved = CustomAIModel.no_workspace_objects.get(id=row["id"])
        self.assertEqual(saved.actual_json, new_config)
        self.assertEqual(saved.user_model_id, row["user_model_id"])
        self.assertEqual((saved.input_token_cost, saved.output_token_cost), (2, 5))
        self.assertEqual(saved.price_history.count(), 2)

        # The bin > Delete, after which the name is free again.
        response = self.client.delete(
            f"{BASE_URL}/custom_models/delete/", {"ids": [row["id"]]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.get(f"{BASE_URL}/custom-models/")
        self.assertEqual(response.data["count"], 0)
        response = self.client.post(
            f"{BASE_URL}/custom_models/create/", create, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_openai(self, _mock_validate):
        self._follow("openai")

    def test_openai_compatible_server(self, _mock_validate):
        self._follow("openai_compatible")

    def test_bedrock(self, _mock_validate):
        self._follow("bedrock")

    def test_sagemaker(self, _mock_validate):
        self._follow("sagemaker")

    def test_vertex_ai(self, _mock_validate):
        self._follow("vertex_ai")

    def test_azure_foundry(self, _mock_validate):
        self._follow("azure_foundry")

    def test_azure_legacy(self, _mock_validate):
        self._follow("azure_legacy")

    def test_configure_custom_model(self, _mock_validate):
        self._follow("custom")

    def test_model_saved_without_a_workspace_is_listed_read_only(self, _mock_validate):
        """The card of such an old row offers no change: every one is refused."""
        model = self.create_custom_model(user_model_id="old-org-model")
        CustomAIModel.no_workspace_objects.filter(id=model.id).update(workspace=None)

        row = self._only_row()
        self.assertTrue(row["read_only"])
        self.assertIsNone(row["config_json"])
        response = self.client.patch(
            f"{BASE_URL}/custom_models/edit/",
            {"id": row["id"], "input_token_cost": 2},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.delete(
            f"{BASE_URL}/custom_models/delete/", {"ids": [row["id"]]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@patch("model_hub.views.custom_model.validate_model_working", return_value=True)
class TestCustomModelMatchPattern(CustomModelsAPITestCase):
    """The create and edit forms send match_pattern and match_priority."""

    def create(self, **extra):
        return self.client.post(
            f"{BASE_URL}/custom_models/create/",
            {
                "model_provider": "openai",
                "model_name": extra.pop("model_name", "acme-model-1"),
                "input_token_cost": 1,
                "output_token_cost": 2,
                "config_json": {"key": "sk-test"},
                **extra,
            },
            format="json",
        )

    def test_create_accepts_and_saves_the_pattern(self, _validate):
        response = self.create(match_pattern="", match_priority=0)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.create(
            model_name="acme-model-2", match_pattern="acme-*", match_priority=7
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        model = CustomAIModel.objects.get(id=response.data["result"]["data"]["id"])
        self.assertEqual((model.match_pattern, model.match_priority), ("acme-*", 7))

    def test_edit_saves_the_pattern_and_a_price_edit_keeps_it(self, _validate):
        model = self.create_custom_model(user_model_id="acme-model-1")
        url = f"{BASE_URL}/custom_models/edit/"

        response = self.client.patch(
            url,
            {
                "id": str(model.id),
                "input_token_cost": 3,
                "match_pattern": "acme-*",
                "match_priority": 3,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        model.refresh_from_db()
        self.assertEqual((model.match_pattern, model.match_priority), ("acme-*", 3))

        response = self.client.patch(
            url, {"id": str(model.id), "input_token_cost": 4}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        model.refresh_from_db()
        self.assertEqual((model.match_pattern, model.match_priority), ("acme-*", 3))

    def test_invalid_patterns_are_refused(self, _validate):
        for index, pattern in enumerate(["a b", "a?", "[x]", "*", "*-mini"]):
            response = self.create(
                model_name=f"bad-pattern-{index}", match_pattern=pattern
            )
            self.assertEqual(response.status_code, 400, pattern)
            self.assertIn(
                "Start with a literal prefix",
                str(response.data["details"]["match_pattern"]),
                pattern,
            )
        self.assertEqual(self.create(match_pattern="acme-*").status_code, 200)

    def test_too_long_pattern_gives_one_error(self, _validate):
        response = self.create(match_pattern="a" * 201)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(response.data["details"]["match_pattern"]), 1)

    def test_read_endpoints_return_the_pattern(self, _validate):
        model = self.create_custom_model(
            user_model_id="acme-model-1", match_pattern="acme-*", match_priority=5
        )

        listed = self.client.get(f"{BASE_URL}/custom-models/").data["results"][0]
        edit = self.client.get(f"{BASE_URL}/custom_models/edit/?id={model.id}")

        self.assertEqual(
            (listed["match_pattern"], listed["match_priority"]), ("acme-*", 5)
        )
        self.assertEqual(
            (
                edit.data["result"]["match_pattern"],
                edit.data["result"]["match_priority"],
            ),
            ("acme-*", 5),
        )


class TestCustomModelPricingCacheInvalidation(CustomModelsAPITestCase):
    """Pricing cached at span ingest must follow model writes (issue #2635)."""

    def setUp(self):
        super().setUp()
        cache.clear()

    def cost(self, model_name):
        pricing = _custom_model_pricing(
            str(self.organization.id), self.workspace, model_name
        )
        return pricing["input_cost"] if pricing else 0

    def test_private_model_invalidates_only_its_workspace(self):
        name = "pricing-cache-private"
        org = str(self.organization.id)
        other = self.same_org_other_workspace
        self.assertIsNone(_custom_model_pricing(org, self.workspace, name))
        self.assertIsNone(_custom_model_pricing(org, other, name))

        with self.captureOnCommitCallbacks(execute=True):
            self.create_custom_model(
                user_model_id=name, workspace=other, input_token_cost=0.5
            )

        self.assertEqual(_custom_model_pricing(org, other, name)["input_cost"], 0.5)
        with self.assertNumQueries(0):
            self.assertIsNone(_custom_model_pricing(org, self.workspace, name))

    def test_org_model_invalidates_only_default_workspace(self):
        name = "pricing-cache-org"
        org = str(self.organization.id)
        other = self.same_org_other_workspace
        self.assertIsNone(_custom_model_pricing(org, self.workspace, name))
        self.assertIsNone(_custom_model_pricing(org, other, name))

        with self.captureOnCommitCallbacks(execute=True):
            clear_workspace_context()
            CustomAIModel.no_workspace_objects.create(
                organization=self.organization,
                user=self.user,
                workspace=None,
                user_model_id=name,
                provider="openai",
                input_token_cost=0.5,
                output_token_cost=0.1,
                key_config={"key": "test-api-key"},
            )

        self.assertEqual(self.cost(name), 0.5)
        with self.assertNumQueries(0):
            self.assertIsNone(_custom_model_pricing(org, other, name))

    def test_creating_model_clears_cached_not_found(self):
        self.assertEqual(self.cost("pricing-cache-model"), 0)

        with self.captureOnCommitCallbacks(execute=True):
            self.create_custom_model(
                user_model_id="pricing-cache-model", input_token_cost=0.5
            )

        self.assertEqual(self.cost("pricing-cache-model"), 0.5)

    def test_invalidation_clears_v4_and_v3_keys_and_publishes_redis_event(self):
        import json
        from unittest.mock import MagicMock, patch

        from django.utils import timezone

        from model_hub.models.custom_models import (
            FI_PRICING_INVALIDATE_CHANNEL,
            custom_model_pricing_cache_key,
            model_name_hash,
        )
        from model_hub.services.custom_model_prices import add_price

        org_id = str(self.organization.id)
        expected_payload = json.dumps(
            {"organization_id": org_id}, separators=(",", ":")
        )
        fake_client = MagicMock()

        with patch(
            "model_hub.models.custom_models.redis.Redis.from_url",
            return_value=fake_client,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                model = self.create_custom_model(
                    user_model_id="pub-model", input_token_cost=1.0
                )
            self.assertEqual(fake_client.publish.call_count, 1)
            fake_client.publish.assert_called_with(
                FI_PRICING_INVALIDATE_CHANNEL, expected_payload
            )

            # Seed both v4 and legacy v3 cache keys; add_price clears both.
            digest = model_name_hash("pub-model", self.organization.id)
            v4_key = custom_model_pricing_cache_key(
                self.organization.id, self.workspace.pk, digest
            )
            v3_key = (
                f"custom_model_pricing:v3:{self.organization.id}:"
                f"{self.workspace.pk}:{digest}"
            )
            cache.set(v4_key, {"input_cost": 1.0, "output_cost": 0.0}, 3600)
            cache.set(v3_key, {"input_cost": 1.0, "output_cost": 0.0}, 3600)

            fake_client.publish.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                add_price(
                    model,
                    {
                        "effective_from": timezone.now(),
                        "input_token_cost": 5.0,
                        "output_token_cost": 10.0,
                    },
                    created_by=self.user,
                )
            self.assertIsNone(cache.get(v4_key))
            self.assertIsNone(cache.get(v3_key))
            fake_client.publish.assert_called_once_with(
                FI_PRICING_INVALIDATE_CHANNEL, expected_payload
            )

            # Edit via save() publishes once.
            fake_client.publish.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                model.input_token_cost = 7.0
                model.save()
            fake_client.publish.assert_called_once_with(
                FI_PRICING_INVALIDATE_CHANNEL, expected_payload
            )

        # A Redis publish error never fails a committed write.
        with patch(
            "model_hub.models.custom_models.redis.Redis.from_url",
            side_effect=RuntimeError("redis down"),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                add_price(
                    model,
                    {
                        "effective_from": timezone.now(),
                        "input_token_cost": 9.0,
                        "output_token_cost": 18.0,
                    },
                    created_by=self.user,
                )
            self.assertEqual(self.cost("pub-model"), 9.0)

    def test_updating_cost_clears_cached_pricing(self):
        model = self.create_custom_model(
            user_model_id="pricing-cache-model", input_token_cost=0.5
        )
        self.assertEqual(self.cost("pricing-cache-model"), 0.5)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"{BASE_URL}/custom-models/{model.id}/",
                {"input_token_cost": 0.75},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(self.cost("pricing-cache-model"), 0.75)

    def test_renaming_model_clears_pricing_under_old_name(self):
        model = self.create_custom_model(
            user_model_id="pricing-cache-model", input_token_cost=0.5
        )
        self.assertEqual(self.cost("pricing-cache-model"), 0.5)

        self.assertEqual(self.cost("pricing-cache-renamed"), 0)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"{BASE_URL}/custom-models/{model.id}/",
                {"model_name": "pricing-cache-renamed"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(self.cost("pricing-cache-model"), 0)
        self.assertEqual(self.cost("pricing-cache-renamed"), 0.5)

    def test_cache_outage_does_not_fail_a_committed_save(self):
        with (
            patch.object(cache, "delete_many", side_effect=ConnectionError),
            self.captureOnCommitCallbacks(execute=True),
        ):
            model = self.create_custom_model(user_model_id="pricing-cache-model")

        self.assertTrue(CustomAIModel.objects.filter(id=model.id).exists())

    def test_deleting_model_clears_cached_pricing(self):
        model = self.create_custom_model(
            user_model_id="pricing-cache-model", input_token_cost=0.5
        )
        self.assertEqual(self.cost("pricing-cache-model"), 0.5)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                f"{BASE_URL}/custom_models/delete/",
                {"ids": [str(model.id)]},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(self.cost("pricing-cache-model"), 0)

    def test_adding_price_effective_now_clears_cached_pricing(self):
        model = self.create_custom_model(
            user_model_id="pricing-cache-model", input_token_cost=0.5
        )
        self.assertEqual(self.cost("pricing-cache-model"), 0.5)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"{BASE_URL}/custom_models/{model.id}/prices/",
                {
                    "effective_from": timezone.now().isoformat(),
                    "input_token_cost": 0.75,
                    "output_token_cost": 0.1,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.assertEqual(self.cost("pricing-cache-model"), 0.75)

    def test_pattern_row_create_and_delete_clear_cached_names(self):
        self.assertEqual(self.cost("acme-model-2"), 0)

        with self.captureOnCommitCallbacks(execute=True):
            model = self.create_custom_model(
                user_model_id="acme-model-1",
                input_token_cost=0.5,
                match_pattern="acme-*",
            )
        self.assertEqual(self.cost("acme-model-2"), 0.5)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                f"{BASE_URL}/custom_models/delete/",
                {"ids": [str(model.id)]},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.cost("acme-model-2"), 0)

    def test_adding_price_to_a_pattern_row_clears_cached_names(self):
        model = self.create_custom_model(
            user_model_id="acme-model-1", input_token_cost=0.5, match_pattern="acme-*"
        )
        self.assertEqual(self.cost("acme-model-2"), 0.5)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"{BASE_URL}/custom_models/{model.id}/prices/",
                {
                    "effective_from": timezone.now().isoformat(),
                    "input_token_cost": 0.75,
                    "output_token_cost": 0.1,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.assertEqual(self.cost("acme-model-2"), 0.75)

    def edit_pattern_after_warming(self, new_pattern):
        model = self.create_custom_model(
            user_model_id="acme-model-1", input_token_cost=0.5, match_pattern="acme-*"
        )
        self.assertEqual(self.cost("acme-model-2"), 0.5)

        with (
            patch("model_hub.views.custom_model.validate_model_working"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"{BASE_URL}/custom_models/edit/",
                {"id": str(model.id), "match_pattern": new_pattern},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        model.refresh_from_db()
        self.assertEqual(model.match_pattern, new_pattern)

    def test_removing_a_pattern_clears_cached_names_it_covered(self):
        self.edit_pattern_after_warming("")

        self.assertEqual(self.cost("acme-model-2"), 0)
        self.assertEqual(self.cost("acme-model-1"), 0.5)

    def test_narrowing_a_pattern_clears_cached_names_it_no_longer_covers(self):
        self.edit_pattern_after_warming("acme-model-1-*")

        self.assertEqual(self.cost("acme-model-2"), 0)
        self.assertEqual(self.cost("acme-model-1-mini"), 0.5)


# =============================================================================
# Authentication Tests
# =============================================================================


class TestCustomModelsAuthentication(CustomModelsAPITestCase):
    """Tests for authentication on all endpoints."""

    def test_unauthenticated_list(self):
        """Test list endpoint requires authentication."""
        self.client.force_authenticate(user=None)

        response = self.client.get(f"{BASE_URL}/custom-models/")

        # API returns 403 Forbidden for unauthenticated requests
        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_simplified_list(self):
        """Test simplified list endpoint requires authentication."""
        self.client.force_authenticate(user=None)

        response = self.client.get(f"{BASE_URL}/custom-models/list/")

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_create(self):
        """Test create endpoint requires authentication."""
        self.client.force_authenticate(user=None)

        response = self.client.post(f"{BASE_URL}/custom_models/create/", {})

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_details_get(self):
        """Test details GET endpoint requires authentication."""
        self.client.force_authenticate(user=None)
        fake_id = uuid.uuid4()

        response = self.client.get(f"{BASE_URL}/custom-models/{fake_id}/")

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_details_post(self):
        """Test details POST endpoint requires authentication."""
        self.client.force_authenticate(user=None)
        fake_id = uuid.uuid4()

        response = self.client.post(f"{BASE_URL}/custom-models/{fake_id}/", {})

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_update_baseline(self):
        """Test update baseline endpoint requires authentication."""
        self.client.force_authenticate(user=None)
        fake_id = uuid.uuid4()

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-baseline/{fake_id}/", {}
        )

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_edit_get(self):
        """Test edit GET endpoint requires authentication."""
        self.client.force_authenticate(user=None)

        response = self.client.get(f"{BASE_URL}/custom_models/edit/")

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_edit_patch(self):
        """Test edit PATCH endpoint requires authentication."""
        self.client.force_authenticate(user=None)

        response = self.client.patch(f"{BASE_URL}/custom_models/edit/", {})

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )

    def test_unauthenticated_delete(self):
        """Test delete endpoint requires authentication."""
        self.client.force_authenticate(user=None)

        response = self.client.delete(f"{BASE_URL}/custom_models/delete/", {})

        self.assertIn(
            response.status_code,
            [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN],
        )


# =============================================================================
# Organization Isolation Tests
# =============================================================================


class TestCustomModelsOrganizationIsolation(CustomModelsAPITestCase):
    """Tests for organization data isolation."""

    def test_cannot_view_other_org_models(self):
        """Test user cannot view models from other organizations."""
        other_model = self.create_custom_model(
            user_model_id="other-org-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/{other_model.id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_cannot_delete_other_org_models(self):
        """Test user cannot delete models from other organizations."""
        other_model = self.create_custom_model(
            user_model_id="other-org-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        data = {"ids": [str(other_model.id)]}

        # Should not error but should not delete
        response = self.client.delete(
            f"{BASE_URL}/custom_models/delete/", data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Model should still exist and not be deleted
        other_model.refresh_from_db()
        self.assertFalse(other_model.deleted)

    def test_list_only_shows_own_org_models(self):
        """Test list only shows models from user's organization."""
        my_model = self.create_custom_model(user_model_id="my-model")
        self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], str(my_model.id))

    def test_cannot_edit_get_other_org_model(self):
        """Test cannot get edit data for another organization's model."""
        other_model = self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        response = self.client.get(
            f"{BASE_URL}/custom_models/edit/?id={other_model.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cannot_update_baseline_other_org(self):
        """Test cannot update baseline for another organization's model."""
        other_model = self.create_custom_model(
            user_model_id="other-model",
            organization=self.other_organization,
            user=self.other_user,
        )

        data = {"environment": "hacked", "model_version": "v666"}

        response = self.client.post(
            f"{BASE_URL}/custom_models/update-baseline/{other_model.id}/",
            data,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


# =============================================================================
# Pagination Tests
# =============================================================================


class TestCustomModelsPagination(CustomModelsAPITestCase):
    """Tests for pagination functionality."""

    def test_list_pagination_default_page_size(self):
        """Test default pagination returns limited results."""
        # Create 15 models
        for i in range(15):
            self.create_custom_model(user_model_id=f"model-{i:02d}")

        response = self.client.get(f"{BASE_URL}/custom-models/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 15)
        # Check pagination fields exist
        self.assertIn("next", response.data)
        self.assertIn("previous", response.data)
        self.assertIn("results", response.data)

    def test_list_pagination_page_navigation(self):
        """Test navigating between pages."""
        # Create 25 models
        for i in range(25):
            self.create_custom_model(user_model_id=f"model-{i:02d}")

        # Get first page
        response = self.client.get(f"{BASE_URL}/custom-models/?page=1&page_size=10")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 10)
        self.assertIsNotNone(response.data["next"])
        self.assertIsNone(response.data["previous"])

        # Get second page
        response = self.client.get(f"{BASE_URL}/custom-models/?page=2&page_size=10")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 10)
        self.assertIsNotNone(response.data["next"])
        self.assertIsNotNone(response.data["previous"])

        # Get third (last) page
        response = self.client.get(f"{BASE_URL}/custom-models/?page=3&page_size=10")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 5)
        self.assertIsNone(response.data["next"])
        self.assertIsNotNone(response.data["previous"])

    def test_simplified_list_custom_limit(self):
        """Test simplified list respects limit parameter."""
        for i in range(10):
            self.create_custom_model(user_model_id=f"model-{i}")

        response = self.client.get(f"{BASE_URL}/custom-models/list/?limit=3")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 3)

    def test_list_pagination_invalid_page(self):
        """Test requesting invalid page number."""
        self.create_custom_model(user_model_id="model-1")

        response = self.client.get(f"{BASE_URL}/custom-models/?page=999")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
